from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Callable, TypeVar, cast

from TeeBotus.features.wirtelprimpf.models import WirtelprimpfAccountState, WirtelprimpfStateError
from TeeBotus.runtime.accounts import AccountStore

WIRTELPRIMPF_STATE_KEY = "wirtelprimpf"

MutationResult = TypeVar("MutationResult")


class WirtelprimpfAccountStateStore:
    """Own only the Wirtelprimpf subschema inside encrypted agent state."""

    def __init__(self, account_store: AccountStore) -> None:
        self.account_store = account_store

    def read(self, account_id: str) -> WirtelprimpfAccountState:
        agent_state = self.account_store.read_agent_state(account_id)
        raw_state = agent_state.get(WIRTELPRIMPF_STATE_KEY)
        parsed_state = WirtelprimpfAccountState.from_mapping(raw_state)
        if isinstance(raw_state, Mapping) and dict(raw_state) == parsed_state.to_mapping():
            return parsed_state
        return self.mutate(account_id, lambda state: (state, state))

    def write(self, account_id: str, state: WirtelprimpfAccountState) -> None:
        if not isinstance(state, WirtelprimpfAccountState):
            raise WirtelprimpfStateError("state must be a WirtelprimpfAccountState")
        self.mutate(account_id, lambda _current: (state, None))

    def mutate(
        self,
        account_id: str,
        mutator: Callable[[WirtelprimpfAccountState], tuple[WirtelprimpfAccountState, MutationResult]],
    ) -> MutationResult:
        def mutate_agent_state(agent_state: dict[str, object]) -> tuple[dict[str, object], MutationResult]:
            current = WirtelprimpfAccountState.from_mapping(agent_state.get(WIRTELPRIMPF_STATE_KEY))
            result = mutator(current)
            if not isinstance(result, tuple) or len(result) != 2 or not isinstance(result[0], WirtelprimpfAccountState):
                raise WirtelprimpfStateError(
                    "wirtelprimpf mutator must return (WirtelprimpfAccountState, domain value)"
                )
            updated_state, domain_value = result
            validated_state = WirtelprimpfAccountState.from_mapping(updated_state.to_mapping())
            updated_agent_state = deepcopy(agent_state)
            updated_agent_state[WIRTELPRIMPF_STATE_KEY] = validated_state.to_mapping()
            return updated_agent_state, domain_value

        return cast(MutationResult, self.account_store.mutate_agent_state(account_id, mutate_agent_state))
