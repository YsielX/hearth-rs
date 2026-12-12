"""Small Python facade over the Rust environment transport.

This module deliberately has no dependency on Gymnasium, Torch, or a learning
algorithm. Adapters for those frameworks can consume the returned dictionaries.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any

from ._native import HearthEnv as _NativeHearthEnv
from .build import source_fingerprint


class HearthEnv:
    """Turn-based, two-player environment with indexed legal actions."""

    def __init__(
        self,
        data_path: str | Path,
        match_config: Mapping[str, Any],
        *,
        seed: int = 0,
        max_steps: int = 1000,
        history_limit: int | None = None,
    ) -> None:
        expected = source_fingerprint()
        actual = (
            _NativeHearthEnv.engine_build()
            if hasattr(_NativeHearthEnv, "engine_build")
            else None
        )
        if expected is not None and expected != actual:
            raise RuntimeError(
                "native extension is stale; rebuild with VIRTUAL_ENV=.venv .venv/bin/maturin develop --release --offline"
            )
        self._native = _NativeHearthEnv(
            str(data_path),
            json.dumps(dict(match_config), separators=(",", ":")),
            seed,
            max_steps,
            history_limit,
        )
        self._match_config = deepcopy(dict(match_config))
        self._known_choices: list[list[dict[str, Any]]] = [[], []]
        raw = self._native.decision_json()
        self._decision: dict[str, Any] | None = json.loads(raw) if raw else None
        self._attach_knowledge()

    def _attach_knowledge(self) -> None:
        if self._decision is not None:
            seat = int(self._decision["actor_seat"])
            self._decision["observation"]["known_choices"] = deepcopy(self._known_choices[seat])
            # Not something the table shows, so not part of the observation:
            # the list a guess about the opponent's face-down cards is made
            # from. A fork deals from the same list.
            self._decision["opponent_deck"] = list(self._match_config["decks"][1 - seat])

    def hidden_faces(self) -> list[str]:
        """Training only: the true card behind each entry of ``observation["hidden"]``.

        A policy must not be given this. It is the target a model is taught to
        guess from what the observation does show.
        """
        return self._native.hidden_faces()

    @property
    def decision(self) -> dict[str, Any] | None:
        return self._decision

    @property
    def pack_hash(self) -> str:
        return self._native.pack_hash()

    @property
    def engine_build(self) -> str:
        return self._native.engine_build()

    @property
    def observation_schema_version(self) -> int:
        return self._native.observation_schema_version()

    @property
    def card_ids(self) -> list[str]:
        return self._native.card_ids()

    @property
    def card_catalog(self) -> list[dict[str, Any]]:
        """Operator-only definitions and Lua source used by feature builders."""

        return json.loads(self._native.card_catalog_json())

    @property
    def match_config(self) -> dict[str, Any]:
        return deepcopy(self._match_config)

    def reset(
        self,
        *,
        seed: int,
        match_config: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if match_config is None:
            raw = self._native.reset_json(seed)
        else:
            next_config = deepcopy(dict(match_config))
            raw = self._native.reset_match_json(
                json.dumps(next_config, separators=(",", ":")), seed
            )
            self._match_config = next_config
        self._decision = json.loads(raw)
        self._known_choices = [[], []]
        self._attach_knowledge()
        return self._decision

    def step(self, action_index: int) -> dict[str, Any]:
        if self._decision is None:
            raise RuntimeError("the episode has ended; call reset()")
        decision = self._decision
        choice = None
        if 0 <= action_index < len(decision["actions"]):
            action = decision["actions"][action_index]
            pending = decision["observation"].get("pending_choice")
            if action["kind"] == "choose" and pending:
                source = None
                for record in reversed(decision["observation"].get("history", {}).get("events", [])):
                    if record["event"]["kind"] == "choice_requested":
                        source = next((e for e in record["event"].get("entities", []) if e.get("role") == "source"), None)
                        break
                choice = {"turn": decision["observation"]["turn"], "source": source,
                          "prompt": pending["prompt"],
                          "option": deepcopy(pending["options"][action["choice_index"]])}
        transition = json.loads(
            self._native.step_json(self._decision["id"], action_index)
        )
        if choice is not None:
            self._known_choices[int(decision["actor_seat"])].append(choice)
        self._decision = transition["next"]
        self._attach_knowledge()
        return transition

    def teacher_request(self, *, allow_concede: bool = False) -> dict[str, Any]:
        if self._decision is None:
            raise RuntimeError("the episode has ended")
        return json.loads(self._native.teacher_request_json(
            self._decision["id"], json.dumps(self._known_choices[self._decision["actor_seat"]]), allow_concede
        ))

    def heuristic_action(self, decision_id: int) -> int:
        return self._native.heuristic_action(decision_id)

    def replay(self) -> dict[str, Any]:
        """Return operator-only reproducibility data, never a policy observation."""

        return json.loads(self._native.replay_json())
