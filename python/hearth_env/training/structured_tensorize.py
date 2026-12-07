"""Explicit relational state features (tensor v5).

Everything here is derived from the acting player's observation and legal
action list. No new information reaches the policy; facts that earlier schemas
left for the network to infer are stated directly.
"""

from __future__ import annotations

from typing import Any

import torch

from .tensorize import AREAS

SLOTS_PER_AREA = 16
SLOT_COUNT = 1 + len(AREAS) * SLOTS_PER_AREA
# current health, may attack now, may be played/used now, may be attacked now
DERIVED_DIM = 4
_USE_KINDS = frozenset(
    {
        "play_card",
        "play_card_at",
        "trade_card",
        "use_card_action",
        "use_hero_power",
        "use_location",
    }
)


def augment(tensorizer: Any, decision: dict[str, Any], out: dict[str, torch.Tensor]) -> None:
    cfg = tensorizer.config
    obs = decision["observation"]
    entities = obs.get("entities", [])
    actions = decision.get("actions", [])
    positions = {entity["entity"]: i for i, entity in enumerate(entities)}

    attackers, usable, attackable = set(), set(), set()
    for action in actions:
        kind = action.get("kind")
        sources = action.get("sources", [])
        if kind == "attack":
            attackers.update(sources)
            if action.get("target") is not None:
                attackable.add(action["target"])
        elif kind in _USE_KINDS:
            usable.update(sources)

    areas = torch.zeros(cfg.max_entities, len(AREAS))
    derived = torch.zeros(cfg.max_entities, DERIVED_DIM)
    slots = torch.zeros(cfg.max_entities, dtype=torch.long)
    for i, entity in enumerate(entities):
        area = AREAS.get(entity.get("area", ""))
        if area is None:
            raise ValueError(f"unknown entity area: {entity.get('area')}")
        areas[i, area] = 1.0
        slots[i] = 1 + area * SLOTS_PER_AREA + min(
            int(entity.get("position", 0)), SLOTS_PER_AREA - 1
        )
        reference = entity["entity"]
        derived[i] = torch.tensor(
            [
                (float(entity.get("max_health", 0)) - float(entity.get("damage", 0))) / 20,
                float(reference in attackers),
                float(reference in usable),
                float(reference in attackable),
            ]
        )
    # The ordinal area scalar implied hand < secret and board ~ hand.
    out["entity_state"][:, 15] = 0
    out["entity_areas"] = areas
    out["entity_derived"] = derived
    out["entity_slots"] = slots

    # A minion placed at index p stands between board[p - 1] and board[p].
    board = obs["self_player"].get("board", [])
    neighbors = torch.full((len(actions), 2), -1, dtype=torch.long)
    for i, action in enumerate(actions):
        place = action.get("board_position")
        if action.get("kind") != "play_card_at" or place is None:
            continue
        if 0 < place <= len(board):
            neighbors[i, 0] = positions.get(board[place - 1], -1)
        if place < len(board):
            neighbors[i, 1] = positions.get(board[place], -1)
    out["action_neighbors"] = neighbors
