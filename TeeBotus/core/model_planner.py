from __future__ import annotations

from inspect import getsource

MODEL_PLANNER_COMMAND = "/planer"
MODEL_PLANNER_COMMANDS = frozenset({MODEL_PLANNER_COMMAND, "/planner", "/model_planer", "/model_planner"})


def build_model_planner_markdown(mode: str) -> str:
    active_mode = str(mode or "").strip().casefold()
    if active_mode not in {"tool", "llm", "none"}:
        active_mode = "unbekannt"
    source_excerpt = _model_planner_source_excerpt()
    return f"""# TeeBotus Model Planner

Konfigurierter Modus: `{active_mode}`

Ein explizites `--llm-plan` oder `--tool-plan` kann diesen Wert fuer genau einen Scheduler-Lauf ueberschreiben. Dieser kurzlebige Override ist im Botstatus nicht als aktiver Zustand beobachtbar.

Konfiguration in `Bot_Verhalten.md`:

```yaml
Proactive:
  model_planner: {active_mode}
```

## Modi

- `tool`: Modell plant ueber validierte Tool-Calls. Direkter Versand ist verboten; Ergebnisse landen in Memory oder Proactive-Outbox.
- `llm`: Modell liefert einen strukturierten Text-/JSON-Plan, der vor Speicherung validiert wird.
- `none`: Kein modellbasierter Planner. Deterministische Reflection, Policy und Dispatch bleiben getrennte Schritte.

## Implementierungsausschnitt

```python
{source_excerpt}
```

`--llm-plan` und `--tool-plan` sind gegenseitig exklusiv. Vor jedem Modellaufruf prueft `should_run_proactive_model_planner`, ob Kandidaten oder ausstehende Outbox-Eintraege existieren. Policy, Review und Versand laufen danach separat.
"""


def _model_planner_source_excerpt() -> str:
    try:
        from TeeBotus.proactive import _effective_model_planners
        from TeeBotus.runtime.proactive_agent import should_run_proactive_model_planner

        return "\n\n".join(
            getsource(function).strip()
            for function in (_effective_model_planners, should_run_proactive_model_planner)
        )
    except (ImportError, OSError, TypeError):
        return "# Implementierungsausschnitt ist in dieser Installation nicht lesbar."
