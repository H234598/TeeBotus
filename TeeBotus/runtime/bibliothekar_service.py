from __future__ import annotations

import importlib.util
import inspect
import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol
from urllib.parse import urlparse

from TeeBotus.runtime.bibliothekar import (
    DEFAULT_MAX_CHUNKS,
    DEFAULT_MAX_PROMPT_CHARS,
    DEFAULT_MAX_QUOTE_CHARS,
    BibliothekarSelection,
    BibliothekarStore,
    _chunk_has_library_source_path,
    _chunk_prompt_item,
    _coerce_bool,
    _prompt_payload,
    _rank_chunks,
)
from TeeBotus.runtime.qdrant import QDRANT_BIBLIOTHEKAR_COLLECTION


HAYSTACK_QDRANT_MODULES = ("haystack_integrations.document_stores.qdrant", "qdrant_haystack")
DEFAULT_BIBLIOTHEKAR_COLLECTION = QDRANT_BIBLIOTHEKAR_COLLECTION
DEFAULT_QDRANT_URL = "http://127.0.0.1:6333"
LOCAL_QDRANT_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
HAYSTACK_SYNC_RETRY_SECONDS = 60.0
LLAMAINDEX_QUERY_RETRY_SECONDS = 60.0
_HAYSTACK_DUPLICATE_POLICY_OVERWRITE: Any | None = None


class _HaystackSyncState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.dirty = False
        self.retry_at = 0.0


_HAYSTACK_SYNC_STATES: dict[tuple[str, str, str], _HaystackSyncState] = {}
_HAYSTACK_SYNC_STATES_GUARD = threading.Lock()


class _LlamaIndexQueryState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.cache: Any | None = None
        self.signature: tuple[int, int, int, int] | None = None
        self.failed = False
        self.retry_at = 0.0


_LLAMAINDEX_QUERY_STATES: dict[str, _LlamaIndexQueryState] = {}
_LLAMAINDEX_QUERY_STATES_GUARD = threading.Lock()
REQUIRED_CITATION_CHUNK_FIELDS = (
    "chunk_id",
    "source_id",
    "title",
    "relative_path",
    "file_path",
    "file_sha256",
    "file_type",
    "language",
    "locator",
    "license",
    "ingested_at",
    "embedding_model",
)
REQUIRED_CITATION_CHUNK_KEYS = (
    *REQUIRED_CITATION_CHUNK_FIELDS,
    "author",
    "page_start",
    "page_end",
    "chapter",
    "section",
    "chunk_index",
)
CHUNK_FILTER_KEYS = frozenset(
    {
        "category",
        "categories",
        "topic",
        "topics",
        "keyword",
        "keywords",
        "file",
        "path",
        "relative_path",
        "file_type",
        "suffix",
        "extension",
        "title",
        "document",
        "document_id",
        "chunk",
        "chunk_id",
    }
)
DOCUMENT_STORE_FILTER_FIELD_MAP = {
    "category": "meta.categories",
    "categories": "meta.categories",
    "topic": "meta.topics",
    "topics": "meta.topics",
    "keyword": "meta.topics",
    "keywords": "meta.topics",
    "file": "meta.relative_path",
    "path": "meta.relative_path",
    "relative_path": "meta.relative_path",
    "file_type": "meta.file_type",
    "suffix": "meta.suffix",
    "extension": "meta.file_type",
    "document": "meta.document_id",
    "document_id": "meta.document_id",
    "chunk": "meta.chunk_id",
    "chunk_id": "meta.chunk_id",
}


@dataclass(frozen=True)
class BibliothekarQuery:
    text: str
    filters: Mapping[str, object] | None = None
    max_prompt_chars: int = DEFAULT_MAX_PROMPT_CHARS
    max_chunks: int = DEFAULT_MAX_CHUNKS
    max_quote_chars: int = DEFAULT_MAX_QUOTE_CHARS


class BibliothekarSyncError(RuntimeError):
    def __init__(self, path: Path, backend: str) -> None:
        self.path = path
        self.backend = str(backend or "unknown")
        super().__init__(f"{self.backend} sync failed after local Bibliothekar persistence")


class BibliothekarBackend(Protocol):
    backend_name: str

    def search(self, query: BibliothekarQuery) -> BibliothekarSelection:
        ...

    def rebuild(self) -> dict[str, Any]:
        ...

    def sync_current(self) -> dict[str, Any]:
        ...


@dataclass(frozen=True)
class BibliothekarServiceHealth:
    instance_name: str
    backend: str
    status: str
    collection: str = ""
    target: str = ""
    documents: int = 0
    chunks: int = 0
    store: str = ""
    error: str = ""


class LocalBibliothekarBackend:
    backend_name = "local"

    def __init__(self, store: BibliothekarStore) -> None:
        self.store = store

    def search(self, query: BibliothekarQuery) -> BibliothekarSelection:
        if query.max_prompt_chars < 1 or query.max_chunks < 1:
            return BibliothekarSelection("", ())
        if query.filters:
            index, all_chunks = self.store.read_snapshot()
            chunks = _apply_chunk_filters(all_chunks, query.filters)
            return _selection_from_chunks(index, chunks, query)
        return self.store.select(
            query.text,
            max_prompt_chars=query.max_prompt_chars,
            max_chunks=query.max_chunks,
            max_quote_chars=query.max_quote_chars,
        )

    def rebuild(self) -> dict[str, Any]:
        return self.store.rebuild()

    def sync_current(self) -> dict[str, Any]:
        return self.store.read_index()


class HaystackBibliothekarBackend:
    backend_name = "haystack"

    def __init__(
        self,
        *,
        instance_name: str,
        instances_dir: str | Path = "instances",
        collection: str = DEFAULT_BIBLIOTHEKAR_COLLECTION,
        qdrant_url: str = DEFAULT_QDRANT_URL,
        fallback_store: BibliothekarStore | None = None,
        document_store_factory: Callable[[], Any] | None = None,
        document_class: type[Any] | None = None,
    ) -> None:
        self.instance_name = str(instance_name or "default")
        self.instances_dir = Path(instances_dir)
        self.collection = str(collection or DEFAULT_BIBLIOTHEKAR_COLLECTION).strip() or DEFAULT_BIBLIOTHEKAR_COLLECTION
        self.qdrant_url = _normalize_local_qdrant_url(qdrant_url)
        self.fallback_store = fallback_store or BibliothekarStore(self.instance_name, self.instances_dir)
        self._document_store_factory = document_store_factory
        self._document_class = document_class
        self._document_store_cache: Any | None = None
        sync_lock_key = (str(self.fallback_store.library_dir.resolve()), self.qdrant_url, self.collection)
        with _HAYSTACK_SYNC_STATES_GUARD:
            self._sync_state = _HAYSTACK_SYNC_STATES.setdefault(sync_lock_key, _HaystackSyncState())
        self._sync_lock = self._sync_state.lock

    def search(self, query: BibliothekarQuery) -> BibliothekarSelection:
        local_backend = LocalBibliothekarBackend(self.fallback_store)
        self._retry_dirty_sync()
        with self._sync_lock:
            sync_dirty = self._sync_state.dirty
        if sync_dirty:
            return local_backend.search(query)
        if not self.available:
            return local_backend.search(query)
        try:
            document_store = self._document_store()
            chunks = self._search_document_store_chunks(document_store, query.filters)
        except Exception:
            return local_backend.search(query)
        if not chunks and _active_chunk_filters(query.filters or {}):
            return local_backend.search(query)
        if not chunks:
            try:
                self.sync_current()
                chunks = self._search_document_store_chunks(document_store, query.filters)
            except Exception:
                return local_backend.search(query)
        if not chunks:
            local_selection = local_backend.search(query)
            if local_selection.selected_ids:
                return local_selection
            return BibliothekarSelection("", ())
        index = self.fallback_store.read_index()
        return _selection_from_chunks(index, _apply_chunk_filters(chunks, query.filters), query)

    def rebuild(self) -> dict[str, Any]:
        with self._sync_lock:
            return self._synchronize_locked(rebuild=True)

    def sync_current(self) -> dict[str, Any]:
        with self._sync_lock:
            return self._synchronize_locked(rebuild=False)

    def _retry_dirty_sync(self) -> None:
        with self._sync_lock:
            if not self._sync_state.dirty or time.monotonic() < self._sync_state.retry_at:
                return
            try:
                self._synchronize_locked(rebuild=False)
            except Exception:
                return

    def _synchronize_locked(self, *, rebuild: bool) -> dict[str, Any]:
        try:
            if rebuild:
                index, chunks = self.fallback_store.rebuild_snapshot()
            else:
                index, chunks = self.fallback_store.read_snapshot()
            synced = self._sync_snapshot(index, chunks)
        except Exception:
            self._sync_state.dirty = True
            self._sync_state.retry_at = time.monotonic() + HAYSTACK_SYNC_RETRY_SECONDS
            raise
        self._sync_state.dirty = False
        self._sync_state.retry_at = 0.0
        return synced

    def _sync_snapshot(self, index: dict[str, Any], chunks: list[dict[str, Any]]) -> dict[str, Any]:
        if not self.available:
            return index
        documents = [self._document_from_chunk(chunk) for chunk in chunks]
        document_store = self._document_store()
        self._delete_stale_documents(document_store, current_ids={str(getattr(document, "id", "")) for document in documents if str(getattr(document, "id", ""))})
        if documents:
            self._write_documents(document_store, documents)
        return index

    @property
    def available(self) -> bool:
        return self._document_store_factory is not None or (_module_available("haystack") and any(_module_available(name) for name in HAYSTACK_QDRANT_MODULES))

    def _document_store(self) -> Any:
        if self._document_store_cache is not None:
            return self._document_store_cache
        if self._document_store_factory is not None:
            self._document_store_cache = self._document_store_factory()
            return self._document_store_cache
        try:
            from haystack_integrations.document_stores.qdrant import QdrantDocumentStore  # type: ignore[import-not-found]
        except ModuleNotFoundError:
            from qdrant_haystack import QdrantDocumentStore  # type: ignore[import-not-found]

        self._document_store_cache = QdrantDocumentStore(url=self.qdrant_url, index=self.collection)
        return self._document_store_cache

    def _document_from_chunk(self, chunk: Mapping[str, Any]) -> Any:
        meta = {
            "chunk_id": str(chunk.get("chunk_id", "")),
            "instance_name": self.instance_name,
            "document_id": str(chunk.get("document_id", "")),
            "source_id": str(chunk.get("source_id", "")),
            "title": str(chunk.get("title", "")),
            "author": str(chunk.get("author", "")),
            "relative_path": str(chunk.get("relative_path", "")),
            "file_path": str(chunk.get("file_path", "") or chunk.get("relative_path", "")),
            "file_sha256": str(chunk.get("file_sha256", "")),
            "file_type": str(chunk.get("file_type", "")),
            "language": str(chunk.get("language", "")),
            "locator": str(chunk.get("locator", "")),
            "suffix": str(chunk.get("suffix", "")),
            "page_start": chunk.get("page_start"),
            "page_end": chunk.get("page_end"),
            "chapter": str(chunk.get("chapter", "")),
            "section": str(chunk.get("section", "")),
            "license": str(chunk.get("license", "")),
            "source_quality": str(chunk.get("source_quality", "")),
            "citation_quality": str(chunk.get("citation_quality", "")),
            "source_quality_reason": str(chunk.get("source_quality_reason", "")),
            "source_requires_human_review": _coerce_bool(chunk.get("source_requires_human_review")),
            "source_harvest_route": str(chunk.get("source_harvest_route", "")),
            "ingested_at": str(chunk.get("ingested_at", "")),
            "chunk_index": chunk.get("chunk_index"),
            "embedding_model": str(chunk.get("embedding_model", "")),
            "topics": list(chunk.get("topics", [])) if isinstance(chunk.get("topics"), list) else [],
            "categories": list(chunk.get("categories", [])) if isinstance(chunk.get("categories"), list) else [],
        }
        document_class = self._document_class
        if document_class is None:
            from haystack import Document  # type: ignore[import-not-found]

            document_class = Document
        try:
            return document_class(content=str(chunk.get("text", "")), meta=meta, id=meta["chunk_id"])
        except TypeError:
            return document_class(content=str(chunk.get("text", "")), meta=meta)

    def _write_documents(self, document_store: Any, documents: list[Any]) -> None:
        write_documents = document_store.write_documents
        if not _document_store_needs_haystack_duplicate_policy(document_store):
            write_documents(documents)
            return
        try:
            parameters = inspect.signature(write_documents).parameters.values()
        except (TypeError, ValueError):
            accepts_policy = True
        else:
            accepts_policy = any(parameter.name == "policy" or parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters)
        if accepts_policy:
            write_documents(documents, policy=_haystack_duplicate_policy_overwrite())
        else:
            write_documents(documents)

    def _delete_stale_documents(self, document_store: Any, *, current_ids: set[str]) -> None:
        existing = self._existing_documents_for_cleanup(document_store)
        stale_ids = [
            str(getattr(document, "id", "") or "")
            for document in existing
            if self._document_belongs_to_instance(document)
            and str(getattr(document, "id", "") or "")
            and str(getattr(document, "id", "") or "") not in current_ids
        ]
        if not stale_ids:
            return
        try:
            delete_documents = document_store.delete_documents
        except AttributeError as exc:
            raise RuntimeError("document store cannot delete stale documents") from exc
        try:
            parameters = inspect.signature(delete_documents).parameters.values()
        except (TypeError, ValueError):
            accepts_document_ids = True
        else:
            accepts_document_ids = any(
                parameter.kind is inspect.Parameter.VAR_KEYWORD
                or (
                    parameter.name == "document_ids"
                    and parameter.kind in {inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY}
                )
                for parameter in parameters
            )
        if accepts_document_ids:
            delete_documents(document_ids=stale_ids)
        else:
            delete_documents(stale_ids)

    def _existing_documents_for_cleanup(self, document_store: Any) -> list[Any]:
        try:
            existing = document_store.filter_documents(filters=self._instance_document_store_filter())
        except AttributeError as exc:
            raise RuntimeError("document store cannot list documents for cleanup") from exc
        except TypeError:
            return self._unfiltered_cleanup_documents(document_store)
        except Exception:
            return self._unfiltered_cleanup_documents(document_store)
        if existing:
            return list(existing)
        return self._unfiltered_cleanup_documents(document_store)

    def _unfiltered_cleanup_documents(self, document_store: Any) -> list[Any]:
        try:
            return list(document_store.filter_documents() or [])
        except AttributeError as exc:
            raise RuntimeError("document store cannot list documents for cleanup") from exc

    def _chunks_from_document_store(self, document_store: Any, *, filters: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        try:
            documents = document_store.filter_documents(filters=filters) if filters else document_store.filter_documents()
        except AttributeError:
            return []
        except TypeError:
            try:
                documents = document_store.filter_documents(filters=filters or {})
            except Exception:
                if not filters:
                    raise
                documents = document_store.filter_documents()
        except Exception:
            if not filters:
                raise
            documents = document_store.filter_documents()
        chunks: list[dict[str, Any]] = []
        for document in documents or []:
            if not self._document_belongs_to_instance(document):
                continue
            meta = getattr(document, "meta", None)
            if not isinstance(meta, Mapping):
                meta = {}
            text = str(getattr(document, "content", "") or "")
            chunk_id = str(meta.get("chunk_id") or getattr(document, "id", "") or "")
            relative_path = str(meta.get("relative_path", "") or meta.get("file_path", ""))
            chunk = {
                "chunk_id": chunk_id,
                "instance_name": str(meta.get("instance_name", "")),
                "document_id": str(meta.get("document_id", "")),
                "source_id": str(meta.get("source_id", "")),
                "title": str(meta.get("title", "")),
                "author": str(meta.get("author", "")),
                "relative_path": relative_path,
                "file_path": str(meta.get("file_path", "") or relative_path),
                "file_sha256": str(meta.get("file_sha256", "")),
                "file_type": str(meta.get("file_type", "")),
                "language": str(meta.get("language", "")),
                "locator": str(meta.get("locator", "")),
                "suffix": str(meta.get("suffix", "")),
                "page_start": meta.get("page_start"),
                "page_end": meta.get("page_end"),
                "chapter": str(meta.get("chapter", "")),
                "section": str(meta.get("section", "")),
                "license": str(meta.get("license", "")),
                "source_quality": str(meta.get("source_quality", "")),
                "citation_quality": str(meta.get("citation_quality", "")),
                "source_quality_reason": str(meta.get("source_quality_reason", "")),
                "source_requires_human_review": _coerce_bool(meta.get("source_requires_human_review")),
                "source_harvest_route": str(meta.get("source_harvest_route", "")),
                "ingested_at": str(meta.get("ingested_at", "")),
                "chunk_index": meta.get("chunk_index"),
                "embedding_model": str(meta.get("embedding_model", "")),
                "topics": list(meta.get("topics", [])) if isinstance(meta.get("topics"), list) else [],
                "categories": list(meta.get("categories", [])) if isinstance(meta.get("categories"), list) else [],
                "text": text,
            }
            if not text or not _chunk_has_required_citation_metadata(chunk):
                continue
            chunks.append(chunk)
        return chunks

    def _document_store_filters(self, filters: Mapping[str, object] | None) -> dict[str, Any]:
        return _and_document_store_filters(self._instance_document_store_filter(), _document_store_filters(filters))

    def _instance_document_store_filter(self) -> dict[str, Any]:
        return {"operator": "AND", "conditions": [{"field": "meta.instance_name", "operator": "in", "value": [self.instance_name]}]}

    def _document_belongs_to_instance(self, document: Any) -> bool:
        meta = getattr(document, "meta", None)
        if not isinstance(meta, Mapping):
            return False
        return str(meta.get("instance_name") or "").strip().casefold() == self.instance_name.casefold()

    def _search_document_store_chunks(self, document_store: Any, filters: Mapping[str, object] | None) -> list[dict[str, Any]]:
        pushed_filters = self._document_store_filters(filters)
        active_filters = _active_chunk_filters(filters or {})
        chunks = self._chunks_from_document_store(document_store, filters=pushed_filters)
        if not active_filters:
            return chunks
        if chunks:
            return _apply_chunk_filters(chunks, filters)
        fallback_chunks = self._chunks_from_document_store(document_store, filters=self._instance_document_store_filter())
        return _apply_chunk_filters(fallback_chunks, filters)


class LlamaIndexBibliothekarBackend:
    backend_name = "llamaindex"

    def __init__(
        self,
        *,
        instance_name: str,
        instances_dir: str | Path = "instances",
        query_engine_factory: Callable[[BibliothekarStore], Any] | None = None,
    ) -> None:
        self.instance_name = instance_name
        self.fallback_store = BibliothekarStore(instance_name, instances_dir)
        self._query_engine_factory = query_engine_factory
        if query_engine_factory is None:
            cache_key = str(self.fallback_store.library_dir.resolve())
            with _LLAMAINDEX_QUERY_STATES_GUARD:
                self._query_engine_state = _LLAMAINDEX_QUERY_STATES.setdefault(cache_key, _LlamaIndexQueryState())
        else:
            self._query_engine_state = _LlamaIndexQueryState()
        self._query_engine_lock = self._query_engine_state.lock

    @property
    def _query_engine_cache(self) -> Any | None:
        return self._query_engine_state.cache

    @_query_engine_cache.setter
    def _query_engine_cache(self, value: Any | None) -> None:
        self._query_engine_state.cache = value

    @property
    def _query_engine_cache_signature(self) -> tuple[int, int, int, int] | None:
        return self._query_engine_state.signature

    @_query_engine_cache_signature.setter
    def _query_engine_cache_signature(self, value: tuple[int, int, int, int] | None) -> None:
        self._query_engine_state.signature = value

    @property
    def available(self) -> bool:
        return self._query_engine_factory is not None or _module_available("llama_index.core")

    def search(self, query: BibliothekarQuery) -> BibliothekarSelection:
        local_backend = LocalBibliothekarBackend(self.fallback_store)
        if not self.available:
            return local_backend.search(query)
        use_local = False
        with self._query_engine_lock:
            if self._query_engine_state.failed and time.monotonic() < self._query_engine_state.retry_at:
                use_local = True
            else:
                try:
                    self.fallback_store.ensure_current()
                    chunks = self._chunks_from_query_engine(query)
                except Exception:
                    self._query_engine_cache = None
                    self._query_engine_cache_signature = None
                    self._query_engine_state.failed = True
                    self._query_engine_state.retry_at = time.monotonic() + LLAMAINDEX_QUERY_RETRY_SECONDS
                    use_local = True
                else:
                    self._query_engine_state.failed = False
                    self._query_engine_state.retry_at = 0.0
        if use_local:
            return local_backend.search(query)
        if not chunks:
            return local_backend.search(query)
        index = self.fallback_store.read_index()
        return _selection_from_chunks(index, _apply_chunk_filters(chunks, query.filters), query)

    def rebuild(self) -> dict[str, Any]:
        index = self.fallback_store.rebuild()
        return self._sync_current_index(index)

    def sync_current(self) -> dict[str, Any]:
        return self._sync_current_index(self.fallback_store.read_index())

    def _sync_current_index(self, index: dict[str, Any]) -> dict[str, Any]:
        with self._query_engine_lock:
            self._query_engine_cache = None
            self._query_engine_cache_signature = None
            self._query_engine_state.failed = False
            self._query_engine_state.retry_at = 0.0
        return index

    def _query_engine(self, max_chunks: int = DEFAULT_MAX_CHUNKS) -> Any:
        with self._query_engine_lock:
            self.fallback_store.ensure_current()
            top_k = max(1, int(max_chunks or DEFAULT_MAX_CHUNKS))
            signature = (*self._chunk_store_signature(), 0 if self._query_engine_factory is not None else top_k)
            if self._query_engine_cache is not None and self._query_engine_cache_signature == signature:
                return self._query_engine_cache
            if self._query_engine_factory is not None:
                self._query_engine_cache = self._query_engine_factory(self.fallback_store)
                self._query_engine_cache_signature = (*self._chunk_store_signature(), 0)
                return self._query_engine_cache
            self._query_engine_cache = self._build_default_query_engine(top_k)
            self._query_engine_cache_signature = signature
            return self._query_engine_cache

    def _chunk_store_signature(self) -> tuple[int, int, int]:
        try:
            stat = self.fallback_store.chunks_path.stat()
        except FileNotFoundError:
            return (-1, -1, -1)
        return (int(stat.st_size), int(stat.st_mtime_ns), int(stat.st_ino))

    def _build_default_query_engine(self, max_chunks: int = DEFAULT_MAX_CHUNKS) -> Any:
        chunks = self.fallback_store.read_chunks()
        documents = [_llamaindex_document_from_chunk(chunk) for chunk in chunks if _chunk_has_required_citation_metadata(chunk)]
        if not documents:
            return _StaticLlamaIndexRetriever([])
        try:
            from llama_index.core import VectorStoreIndex  # type: ignore[import-not-found]
        except ModuleNotFoundError as exc:
            raise RuntimeError("missing optional dependency: llama-index-core") from exc

        embed_model = _llamaindex_mock_embedding()
        index = _llamaindex_vector_index_from_documents(VectorStoreIndex, documents, embed_model)
        retriever = index.as_retriever(similarity_top_k=max(1, int(max_chunks or DEFAULT_MAX_CHUNKS)))
        return _LlamaIndexRetrieverAdapter(retriever)

    def _chunks_from_query_engine(self, query: BibliothekarQuery) -> list[dict[str, Any]]:
        with self._query_engine_lock:
            engine = self._query_engine(query.max_chunks)
            for method_name in ("query", "chat", "search", "retrieve"):
                method = getattr(engine, method_name, None)
                if not callable(method):
                    continue
                result = method(query.text)
                chunks = _coerce_query_engine_chunks(result)
                if chunks:
                    return [chunk for chunk in chunks if self._chunk_belongs_to_instance(chunk)]
            return []

    def _chunk_belongs_to_instance(self, chunk: Mapping[str, Any]) -> bool:
        chunk_instance = str(chunk.get("instance_name") or "").strip()
        return not chunk_instance or chunk_instance.casefold() == self.instance_name.casefold()


class _StaticLlamaIndexRetriever:
    def __init__(self, chunks: list[dict[str, Any]]) -> None:
        self.chunks = chunks

    def retrieve(self, _query_text: str) -> list[dict[str, Any]]:
        return self.chunks


class _LlamaIndexRetrieverAdapter:
    def __init__(self, retriever: Any) -> None:
        self.retriever = retriever

    def retrieve(self, query_text: str) -> list[Any]:
        return list(self.retriever.retrieve(query_text) or [])


class BibliothekarService:
    def __init__(self, backend: BibliothekarBackend) -> None:
        self.backend = backend

    @classmethod
    def local(cls, instance_name: str, instances_dir: str | Path = "instances") -> BibliothekarService:
        return cls(LocalBibliothekarBackend(BibliothekarStore(instance_name, instances_dir)))

    @classmethod
    def from_instructions(
        cls,
        instance_name: str,
        instances_dir: str | Path,
        instructions: object,
    ) -> BibliothekarService:
        backend = _normalize_backend(getattr(instructions, "bibliothekar_backend", "local"))
        if backend == "haystack":
            return cls(
                HaystackBibliothekarBackend(
                    instance_name=instance_name,
                    instances_dir=instances_dir,
                    collection=str(getattr(instructions, "bibliothekar_collection", "") or DEFAULT_BIBLIOTHEKAR_COLLECTION),
                    qdrant_url=str(getattr(instructions, "bibliothekar_qdrant_url", "") or DEFAULT_QDRANT_URL),
                )
            )
        if backend == "llamaindex":
            return cls(LlamaIndexBibliothekarBackend(instance_name=instance_name, instances_dir=instances_dir))
        return cls.local(instance_name, instances_dir)

    @property
    def backend_name(self) -> str:
        return self.backend.backend_name

    @property
    def collection(self) -> str:
        return str(getattr(self.backend, "collection", "") or "")

    def search(
        self,
        query_text: str,
        *,
        filters: Mapping[str, object] | None = None,
        max_prompt_chars: int = DEFAULT_MAX_PROMPT_CHARS,
        max_chunks: int = DEFAULT_MAX_CHUNKS,
        max_quote_chars: int = DEFAULT_MAX_QUOTE_CHARS,
    ) -> BibliothekarSelection:
        return self.backend.search(
            BibliothekarQuery(
                text=query_text,
                filters=filters,
                max_prompt_chars=max_prompt_chars,
                max_chunks=max_chunks,
                max_quote_chars=max_quote_chars,
            )
        )

    def rebuild(self) -> dict[str, Any]:
        return self.backend.rebuild()

    def ingest_markdown_artifact(
        self,
        text: str,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> Path:
        store = getattr(self.backend, "store", None) or getattr(self.backend, "fallback_store", None)
        if not isinstance(store, BibliothekarStore):
            raise RuntimeError("Bibliothekar backend has no local artifact store")
        path = store.ingest_markdown_artifact(text, metadata=metadata)
        if not isinstance(self.backend, LocalBibliothekarBackend):
            try:
                self.backend.sync_current()
            except Exception as exc:
                raise BibliothekarSyncError(path, self.backend_name) from exc
        return path

    def select(
        self,
        query_text: str,
        *,
        max_prompt_chars: int = DEFAULT_MAX_PROMPT_CHARS,
        max_chunks: int = DEFAULT_MAX_CHUNKS,
        max_quote_chars: int = DEFAULT_MAX_QUOTE_CHARS,
    ) -> BibliothekarSelection:
        return self.search(
            query_text,
            max_prompt_chars=max_prompt_chars,
            max_chunks=max_chunks,
            max_quote_chars=max_quote_chars,
        )


def check_bibliothekar_service(instance_name: str, instances_dir: str | Path, instructions: object) -> BibliothekarServiceHealth:
    backend = _normalize_backend(getattr(instructions, "bibliothekar_backend", "local"))
    collection = str(getattr(instructions, "bibliothekar_collection", "") or DEFAULT_BIBLIOTHEKAR_COLLECTION)
    qdrant_url = str(getattr(instructions, "bibliothekar_qdrant_url", "") or DEFAULT_QDRANT_URL)
    if not bool(getattr(instructions, "bibliothekar_enabled", True)):
        return BibliothekarServiceHealth(instance_name, backend, "disabled", collection=collection, target=qdrant_url if backend == "haystack" else "")
    if backend == "haystack":
        try:
            qdrant_url = _normalize_local_qdrant_url(qdrant_url)
        except ValueError as exc:
            return BibliothekarServiceHealth(
                instance_name,
                "haystack",
                "unavailable",
                collection=collection,
                target=qdrant_url,
                store="qdrant",
                error=str(exc),
            )
        missing = []
        if not _module_available("haystack"):
            missing.append("haystack")
        if not any(_module_available(name) for name in HAYSTACK_QDRANT_MODULES):
            missing.append("haystack_integrations.document_stores.qdrant")
        if missing:
            return BibliothekarServiceHealth(
                instance_name,
                "haystack",
                "unavailable",
                collection=collection,
                target=qdrant_url,
                store="qdrant",
                error=f"missing optional dependency: {', '.join(missing)}",
            )
        haystack_backend = HaystackBibliothekarBackend(
            instance_name=instance_name,
            instances_dir=instances_dir,
            collection=collection,
            qdrant_url=qdrant_url,
        )
        try:
            document_store = haystack_backend._document_store()
            try:
                document_store.filter_documents()
            except TypeError:
                document_store.filter_documents(filters={})
        except Exception as exc:  # noqa: BLE001 - status should report backend reachability, not crash.
            return BibliothekarServiceHealth(
                instance_name,
                "haystack",
                "unreachable",
                collection=collection,
                target=qdrant_url,
                store="qdrant",
                error=f"{type(exc).__name__}: {exc}",
            )
        try:
            index = haystack_backend.fallback_store.read_index()
        except OSError as exc:
            return BibliothekarServiceHealth(
                instance_name,
                "haystack",
                "broken",
                collection=collection,
                target=qdrant_url,
                store="qdrant",
                error=str(exc),
            )
        documents = index.get("documents") if isinstance(index.get("documents"), dict) else {}
        with haystack_backend._sync_lock:
            sync_dirty = haystack_backend._sync_state.dirty
        return BibliothekarServiceHealth(
            instance_name,
            "haystack",
            "degraded" if sync_dirty else "reachable",
            collection=collection,
            target=qdrant_url,
            store="qdrant",
            documents=len(documents),
            chunks=int(index.get("chunk_count") or 0),
            error="local fallback active after backend sync failure" if sync_dirty else "",
        )
    if backend == "llamaindex":
        store = BibliothekarStore(instance_name, instances_dir)
        try:
            index = store.read_index()
        except OSError as exc:
            return BibliothekarServiceHealth(instance_name, "llamaindex", "broken", error=str(exc))
        documents = index.get("documents") if isinstance(index.get("documents"), dict) else {}
        if not _module_available("llama_index.core"):
            return BibliothekarServiceHealth(
                instance_name,
                "llamaindex",
                "unavailable",
                collection=collection,
                documents=len(documents),
                chunks=int(index.get("chunk_count") or 0),
                store="json",
                error="missing optional dependency: llama-index-core",
            )
        backend = LlamaIndexBibliothekarBackend(instance_name=instance_name, instances_dir=instances_dir)
        with backend._query_engine_lock:
            query_failed = backend._query_engine_state.failed
        if query_failed:
            return BibliothekarServiceHealth(
                instance_name,
                "llamaindex",
                "degraded",
                collection=collection,
                documents=len(documents),
                chunks=int(index.get("chunk_count") or 0),
                store="llamaindex",
                target="local_in_memory",
                error="local fallback active after query engine failure",
            )
        try:
            backend._query_engine()
        except Exception as exc:  # noqa: BLE001 - runtime-status should diagnose optional pilot failures.
            return BibliothekarServiceHealth(
                instance_name,
                "llamaindex",
                "unavailable",
                collection=collection,
                documents=len(documents),
                chunks=int(index.get("chunk_count") or 0),
                store="json",
                error=f"llamaindex query engine unavailable: {type(exc).__name__}: {exc}",
            )
        return BibliothekarServiceHealth(
            instance_name,
            "llamaindex",
            "ready",
            collection=collection,
            documents=len(documents),
            chunks=int(index.get("chunk_count") or 0),
            store="llamaindex",
            target="local_in_memory",
        )
    store = BibliothekarStore(instance_name, instances_dir)
    try:
        index = store.read_index()
    except OSError as exc:
        return BibliothekarServiceHealth(instance_name, "local", "broken", error=str(exc))
    documents = index.get("documents") if isinstance(index.get("documents"), dict) else {}
    return BibliothekarServiceHealth(
        instance_name,
        "local",
        "ready",
        collection=collection,
        documents=len(documents),
        chunks=int(index.get("chunk_count") or 0),
        store="json",
    )


def _normalize_backend(value: object) -> str:
    backend = str(value or "local").strip().casefold().replace("-", "_")
    if backend in {"haystack", "qdrant", "haystack_qdrant"}:
        return "haystack"
    if backend in {"llamaindex", "llama_index", "llamaindex_backend"}:
        return "llamaindex"
    return "local"


def _coerce_query_engine_chunks(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    items = value
    if hasattr(value, "source_nodes"):
        items = getattr(value, "source_nodes")
    if not isinstance(items, (list, tuple)):
        return []
    chunks: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, dict):
            chunk = dict(item)
        else:
            node = getattr(item, "node", item)
            metadata = getattr(node, "metadata", None)
            if not isinstance(metadata, Mapping):
                metadata = {}
            text = _llamaindex_node_text(node)
            chunk = {**dict(metadata), "text": text}
        if _chunk_has_required_citation_metadata(chunk):
            chunks.append(chunk)
    return chunks


def _llamaindex_node_text(node: Any) -> str:
    text = getattr(node, "text", "")
    if text:
        return str(text)
    get_content = getattr(node, "get_content", None)
    if callable(get_content):
        try:
            return str(get_content())
        except TypeError:
            try:
                return str(get_content(metadata_mode="none"))
            except Exception:
                return ""
        except Exception:
            return ""
    return ""


def _llamaindex_document_from_chunk(chunk: Mapping[str, Any]) -> Any:
    try:
        from llama_index.core import Document  # type: ignore[import-not-found]
    except ModuleNotFoundError as exc:
        raise RuntimeError("missing optional dependency: llama-index-core") from exc
    metadata = {key: value for key, value in dict(chunk).items() if key != "text"}
    text = str(chunk.get("text") or "")
    chunk_id = str(chunk.get("chunk_id") or "")
    try:
        return Document(text=text, metadata=metadata, id_=chunk_id)
    except TypeError:
        return Document(text=text, metadata=metadata)


def _llamaindex_mock_embedding() -> Any:
    import_errors: list[str] = []
    for module_name in ("llama_index.core.embeddings", "llama_index.core.embeddings.mock_embed_model"):
        try:
            module = __import__(module_name, fromlist=["MockEmbedding"])
        except ModuleNotFoundError as exc:
            import_errors.append(str(exc))
            continue
        mock_embedding = getattr(module, "MockEmbedding", None)
        if mock_embedding is not None:
            return mock_embedding(embed_dim=384)
    raise RuntimeError("missing optional dependency: llama-index-core MockEmbedding: " + "; ".join(import_errors))


def _llamaindex_vector_index_from_documents(vector_store_index: Any, documents: list[Any], embed_model: Any) -> Any:
    for kwargs in (
        {"embed_model": embed_model, "show_progress": False},
        {"embed_model": embed_model},
    ):
        try:
            return vector_store_index.from_documents(documents, **kwargs)
        except TypeError:
            continue
    raise RuntimeError("llama-index-core VectorStoreIndex does not accept an explicit local embed_model")


def _normalize_local_qdrant_url(value: object) -> str:
    raw = str(value or DEFAULT_QDRANT_URL).strip() or DEFAULT_QDRANT_URL
    try:
        parsed = urlparse(raw)
    except ValueError as exc:
        raise ValueError("Bibliothekar Qdrant URL must be a valid URL.") from exc
    if not parsed.scheme or not parsed.netloc:
        raise ValueError("Bibliothekar Qdrant URL must include scheme and host.")
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("Bibliothekar Qdrant URL must use http or https.")
    host = (parsed.hostname or "").strip().casefold()
    if host not in LOCAL_QDRANT_HOSTS:
        raise ValueError("Bibliothekar Qdrant URL must stay local on 127.0.0.1, localhost or ::1.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Bibliothekar Qdrant URL must include a valid port if one is specified.") from exc
    if port is None:
        raise ValueError("Bibliothekar Qdrant URL must include an explicit port.")
    if port <= 0:
        raise ValueError("Bibliothekar Qdrant URL must include a valid port.")
    if parsed.username or parsed.password:
        raise ValueError("Bibliothekar Qdrant URL must not contain credentials.")
    if parsed.query or parsed.fragment:
        raise ValueError("Bibliothekar Qdrant URL must not contain query parameters or fragments.")
    if parsed.path not in {"", "/"}:
        raise ValueError("Bibliothekar Qdrant URL must be a base URL without a path.")
    return raw.rstrip("/")


def _selection_from_chunks(index: Mapping[str, Any], chunks: list[dict[str, Any]], query: BibliothekarQuery) -> BibliothekarSelection:
    if not chunks or query.max_prompt_chars < 1 or query.max_chunks < 1:
        return BibliothekarSelection("", ())
    selected = _rank_chunks(chunks, query.text)[: query.max_chunks]
    prompt_items: list[dict[str, Any]] = []
    selected_ids: list[str] = []
    for chunk in selected:
        item = _chunk_prompt_item(chunk, max_quote_chars=query.max_quote_chars)
        candidate_text = json.dumps(_prompt_payload(index, [*prompt_items, item]), ensure_ascii=False, indent=2)
        if len(candidate_text) > query.max_prompt_chars:
            if prompt_items:
                break
            item["quote"] = str(item.get("quote", ""))[: max(200, query.max_prompt_chars // 3)].rstrip() + "\n[gekuerzt]"
            candidate_text = json.dumps(_prompt_payload(index, [item]), ensure_ascii=False, indent=2)
            if len(candidate_text) > query.max_prompt_chars:
                break
        prompt_items.append(item)
        selected_ids.append(str(item["chunk_id"]))
    if not prompt_items:
        return BibliothekarSelection("", ())
    return BibliothekarSelection(
        prompt_text=json.dumps(_prompt_payload(index, prompt_items), ensure_ascii=False, indent=2),
        selected_ids=tuple(selected_ids),
    )


def _apply_chunk_filters(chunks: list[dict[str, Any]], filters: Mapping[str, object] | None) -> list[dict[str, Any]]:
    if not filters:
        return chunks
    active = _active_chunk_filters(filters)
    if not active:
        return chunks
    return [chunk for chunk in chunks if all(_chunk_matches_filter(chunk, key, value) for key, value in active.items())]


def _active_chunk_filters(filters: Mapping[str, object]) -> dict[str, object]:
    active: dict[str, object] = {}
    for raw_key, raw_value in filters.items():
        key = str(raw_key or "").strip().casefold()
        if key not in CHUNK_FILTER_KEYS or not _filter_values(raw_value):
            continue
        active[key] = raw_value
    return active


def _document_store_filters(filters: Mapping[str, object] | None) -> dict[str, Any] | None:
    if not filters:
        return None
    conditions = []
    for raw_key, raw_value in filters.items():
        key = str(raw_key or "").strip().casefold()
        field = DOCUMENT_STORE_FILTER_FIELD_MAP.get(key)
        values = list(_document_store_filter_values(key, _filter_values(raw_value)))
        if not field or not values:
            continue
        conditions.append({"field": field, "operator": "in", "value": values})
    if not conditions:
        return None
    return {"operator": "AND", "conditions": conditions}


def _and_document_store_filters(*filters: Mapping[str, Any] | None) -> dict[str, Any]:
    conditions: list[dict[str, Any]] = []
    for filter_doc in filters:
        if not isinstance(filter_doc, Mapping):
            continue
        if filter_doc.get("operator") == "AND" and isinstance(filter_doc.get("conditions"), list):
            conditions.extend(condition for condition in filter_doc["conditions"] if isinstance(condition, dict))
            continue
        conditions.append(dict(filter_doc))
    return {"operator": "AND", "conditions": conditions}


def _chunk_matches_filter(chunk: Mapping[str, Any], key: str, value: object) -> bool:
    values = _filter_values(value)
    if not values:
        return True
    if key in {"category", "categories"}:
        return _any_exact_match(chunk.get("categories"), values)
    if key in {"topic", "topics", "keyword", "keywords"}:
        return _any_exact_match(chunk.get("topics"), values)
    if key in {"file", "path", "relative_path"}:
        return _any_substring_match(chunk.get("relative_path"), values)
    if key == "suffix":
        return _any_exact_match(chunk.get("suffix"), _suffix_filter_values(values))
    if key in {"extension", "file_type"}:
        return _any_exact_match(chunk.get("file_type"), _extension_filter_values(values)) or _any_exact_match(
            chunk.get("suffix"),
            _suffix_filter_values(values),
        )
    if key in {"title"}:
        return _any_substring_match(chunk.get("title"), values)
    if key in {"document", "document_id"}:
        return _any_exact_match(chunk.get("document_id"), values)
    if key in {"chunk", "chunk_id"}:
        return _any_exact_match(chunk.get("chunk_id"), values)
    return True


def _chunk_has_required_citation_metadata(chunk: Mapping[str, Any]) -> bool:
    return bool(str(chunk.get("text") or "").strip()) and all(field in chunk for field in REQUIRED_CITATION_CHUNK_KEYS) and all(
        str(chunk.get(field) or "").strip() for field in REQUIRED_CITATION_CHUNK_FIELDS
    ) and _chunk_has_library_source_path(dict(chunk))


def _filter_values(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
    else:
        items = [value]
    return tuple(_normalize_filter_text(item) for item in items if _normalize_filter_text(item))


def _document_store_filter_values(key: str, values: tuple[str, ...]) -> tuple[str, ...]:
    if key == "suffix":
        return _suffix_filter_values(values)
    if key in {"extension", "file_type"}:
        return _extension_filter_values(values)
    return values


def _suffix_filter_values(values: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(f".{value.lstrip('.')}" for value in values if value.strip("."))


def _extension_filter_values(values: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(value.lstrip(".") for value in values if value.strip("."))


def _any_exact_match(candidate: object, values: tuple[str, ...]) -> bool:
    candidate_values = _filter_values(candidate)
    return any(item in values for item in candidate_values)


def _any_substring_match(candidate: object, values: tuple[str, ...]) -> bool:
    candidate_values = _filter_values(candidate)
    return any(value in item for item in candidate_values for value in values)


def _normalize_filter_text(value: object) -> str:
    return str(value or "").strip().casefold()


def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        return False


def _document_store_needs_haystack_duplicate_policy(document_store: Any) -> bool:
    module_name = str(type(document_store).__module__ or "")
    return module_name.startswith("haystack") or module_name.startswith("qdrant_haystack")


def _haystack_duplicate_policy_overwrite() -> Any:
    global _HAYSTACK_DUPLICATE_POLICY_OVERWRITE
    if _HAYSTACK_DUPLICATE_POLICY_OVERWRITE is None:
        from haystack.document_stores.types import DuplicatePolicy  # type: ignore[import-not-found]

        _HAYSTACK_DUPLICATE_POLICY_OVERWRITE = DuplicatePolicy.OVERWRITE
    return _HAYSTACK_DUPLICATE_POLICY_OVERWRITE


__all__ = [
    "BibliothekarBackend",
    "BibliothekarQuery",
    "BibliothekarService",
    "BibliothekarServiceHealth",
    "HaystackBibliothekarBackend",
    "LlamaIndexBibliothekarBackend",
    "LocalBibliothekarBackend",
    "check_bibliothekar_service",
]
