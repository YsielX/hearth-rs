"""Next-state prediction: what does this action change?

Final results are a sparse signal for the card encoder: a game gives one bit
shared by every card that was played in it. The engine can say exactly what an
action did, for every decision and at no cost. Two consecutive decisions of the
same player are the state before and after one action; the head defined here
predicts the second from the first.

Targets, all from the acting player's own observations:

* per entity: where it is afterwards (one of the areas, or gone), the change
  of its attack, maximum health, damage, armour, cost and controller, and the
  keywords and status flags it has afterwards;
* per player: change of deck, hand, mana, overload, secret and board counts;
* newly visible entities: how many per side and area, and the total attack
  and health that entered play per side.

Random effects make some of this unpredictable; the squared-error-like losses
then learn the expectation. The prediction is trained on the action that was
taken and is never used to choose an action.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Any

import torch
from torch import nn

from .semantics import KEYWORD_INDEX, KEYWORDS
from .tensorize import AREAS

GONE = len(AREAS)
AREA_CLASSES = len(AREAS) + 1
ENTITY_FIELDS = ("attack", "max_health", "damage", "armor", "cost")
# The last entity value is the change of controller: -1, 0 or +1.
ENTITY_SCALE = (4.0, 4.0, 4.0, 4.0, 4.0, 1.0)
FLAGS = ("frozen", "silenced")
FLAG_DIM = len(KEYWORDS) + len(FLAGS)
PLAYER_FIELDS = (
    "deck_size",
    "hand_size",
    "mana",
    "max_mana",
    "temporary_mana",
    "overload_pending",
    "secrets_count",
    "board",
)
PLAYER_DIM = 2 * len(PLAYER_FIELDS)
PLAYER_SCALE = 2.0
# Per side: new entities by area, then attack and health that entered play.
NEW_DIM = 2 * (len(AREAS) + 2)
NEW_SCALE = (*([2.0] * len(AREAS)), 4.0, 4.0) * 2
_IN_PLAY = frozenset({"board", "weapon", "hero"})
_SIDES = ("self_player", "opponent")
# The state after these is the opponent's, the end of the game or a new hand.
SKIPPED_KINDS = frozenset({"end_turn", "concede", "mulligan"})
PLAY_KINDS = frozenset(
    {"play_card", "play_card_at", "use_card_action", "trade_card", "use_location"}
)


def transition_pairs(
    episode: dict[str, Any],
) -> Iterator[tuple[dict[str, Any], int, dict[str, Any], list[str]]]:
    """(decision, action index, next decision, own deck) for in-turn actions."""
    if episode.get("error"):
        return
    decks = episode["match_config"]["decks"]
    steps = episode["steps"]
    for current, following in zip(steps, steps[1:]):
        decision = current["decision"]
        index = int(current["action_index"])
        seat = int(decision["actor_seat"])
        if (
            decision["actions"][index]["kind"] in SKIPPED_KINDS
            or int(following["decision"]["actor_seat"]) != seat
        ):
            continue
        yield decision, index, following["decision"], list(decks[seat])


def acting_card(decision: dict[str, Any], action: dict[str, Any]) -> str | None:
    """The card an action plays or uses, if it has one."""
    if action.get("semantic_card_id"):
        return action["semantic_card_id"]
    sources = action.get("sources") or []
    if not sources:
        return None
    for entity in decision["observation"].get("entities", []):
        if entity["entity"] == sources[0]:
            return entity.get("card_id")
    return None


def _flags(entity: dict[str, Any]) -> list[float]:
    values = [0.0] * FLAG_DIM
    for keyword in entity.get("keywords", []):
        values[KEYWORD_INDEX[keyword]] = 1.0
    for offset, name in enumerate(FLAGS):
        values[len(KEYWORDS) + offset] = float(bool(entity.get(name)))
    return values


def _player(player: dict[str, Any]) -> list[float]:
    return [
        float(len(player.get(name, [])) if name == "board" else player.get(name, 0))
        for name in PLAYER_FIELDS
    ]


def transition_targets(
    max_entities: int, decision: dict[str, Any], following: dict[str, Any]
) -> dict[str, torch.Tensor]:
    """Targets aligned with the entity order of ``Tensorizer.encode(decision)``."""
    before = decision["observation"]
    after = following["observation"]
    entities = before.get("entities", [])[:max_entities]
    later = {entity["entity"]: entity for entity in after.get("entities", [])}

    area = torch.full((max_entities,), -100, dtype=torch.long)
    current_area = torch.full((max_entities,), -100, dtype=torch.long)
    delta = torch.zeros(max_entities, len(ENTITY_SCALE))
    flags = torch.zeros(max_entities, FLAG_DIM)
    current_flags = torch.zeros(max_entities, FLAG_DIM)
    present = torch.zeros(max_entities, dtype=torch.bool)
    for i, entity in enumerate(entities):
        current_flags[i] = torch.tensor(_flags(entity))
        current_area[i] = AREAS[entity["area"]]
        next_entity = later.get(entity["entity"])
        if next_entity is None:
            area[i] = GONE
            continue
        area[i] = AREAS[next_entity["area"]]
        present[i] = True
        changes = [
            float(next_entity.get(name, 0)) - float(entity.get(name, 0))
            for name in ENTITY_FIELDS
        ]
        changes.append(
            float(next_entity.get("controller") == "self_player")
            - float(entity.get("controller") == "self_player")
        )
        delta[i] = torch.tensor(changes) / torch.tensor(ENTITY_SCALE)
        flags[i] = torch.tensor(_flags(next_entity))

    player = []
    for side in _SIDES:
        player.extend(
            (new - old) / PLAYER_SCALE
            for old, new in zip(_player(before[side]), _player(after[side]), strict=True)
        )
    known = {entity["entity"] for entity in before.get("entities", [])}
    new = [0.0] * NEW_DIM
    width = len(AREAS) + 2
    for entity in after.get("entities", []):
        if entity["entity"] in known:
            continue
        base = width * (0 if entity.get("controller") == "self_player" else 1)
        new[base + AREAS[entity["area"]]] += 1.0
        if entity["area"] in _IN_PLAY:
            new[base + len(AREAS)] += float(entity.get("attack", 0))
            new[base + len(AREAS) + 1] += float(entity.get("max_health", 0))
    return {
        "next_area": area,
        "current_area": current_area,
        "next_delta": delta,
        "next_flags": flags,
        "current_flags": current_flags,
        "next_present": present,
        "next_player": torch.tensor(player),
        "next_new": torch.tensor(new) / torch.tensor(NEW_SCALE),
    }


_ENTITY_TARGETS = (
    "next_area", "current_area", "next_delta", "next_flags", "current_flags",
    "next_present",
)


def collate_targets(
    samples: Sequence[dict[str, torch.Tensor]], entities: int
) -> dict[str, torch.Tensor]:
    """Stack targets; ``entities`` is the entity length of the collated batch."""
    output = {key: torch.stack([sample[key] for sample in samples]) for key in samples[0]}
    for key in _ENTITY_TARGETS:
        output[key] = output[key][:, :entities]
    return output


class TransitionHead(nn.Module):
    """Predicts the state after the chosen action from the encoded state."""

    def __init__(
        self, hidden: int, action_width: int, attention_heads: int, dropout: float
    ) -> None:
        super().__init__()
        self.action = nn.Sequential(nn.Linear(action_width, hidden), nn.GELU())
        # 0: uninvolved, 1: a source of the action, 2: its target.
        self.role = nn.Embedding(3, hidden)
        self.summary = nn.Linear(hidden * 2, hidden)
        layer = nn.TransformerEncoderLayer(
            hidden, attention_heads, hidden * 3, dropout, batch_first=True,
            norm_first=True,
        )
        # Effects relate entities to each other ("the weakest enemy minion");
        # one more round of attention lets the action reach all of them.
        self.mixer = nn.TransformerEncoder(layer, 1, enable_nested_tensor=False)
        self.entity_output = nn.Sequential(
            nn.LayerNorm(hidden),
            nn.Linear(hidden, hidden),
            nn.GELU(),
            nn.Linear(hidden, AREA_CLASSES + len(ENTITY_SCALE) + FLAG_DIM),
        )
        self.state_output = nn.Sequential(
            nn.LayerNorm(hidden),
            nn.Linear(hidden, hidden),
            nn.GELU(),
            nn.Linear(hidden, PLAYER_DIM + NEW_DIM),
        )
        # Start from "the action changes nothing" and learn the differences.
        for output in (self.entity_output[-1], self.state_output[-1]):
            nn.init.zeros_(output.weight)
            nn.init.zeros_(output.bias)

    def forward(
        self,
        entity: torch.Tensor,
        entity_mask: torch.Tensor,
        context: torch.Tensor,
        action: torch.Tensor,
        sources: torch.Tensor,
        target: torch.Tensor,
    ) -> dict[str, torch.Tensor]:
        """``sources`` [B, S] and ``target`` [B] are entity positions or -1."""
        count = entity.shape[1]
        positions = torch.arange(count, device=entity.device)
        role = (sources.unsqueeze(-1) == positions).any(1).long()
        role = torch.where(target.unsqueeze(-1) == positions, 2, role)
        chosen = self.action(action)
        tokens = torch.cat(
            (
                (self.summary(context) + chosen).unsqueeze(1),
                entity + chosen.unsqueeze(1) + self.role(role),
            ),
            1,
        )
        mask = torch.cat((torch.ones_like(entity_mask[:, :1]), entity_mask), 1)
        tokens = self.mixer(tokens, src_key_padding_mask=~mask)
        per_entity = self.entity_output(tokens[:, 1:])
        state = self.state_output(tokens[:, 0])
        area, delta, flags = per_entity.split(
            (AREA_CLASSES, len(ENTITY_SCALE), FLAG_DIM), -1
        )
        return {
            "area": area,
            "delta": delta,
            "flags": flags,
            "player": state[:, :PLAYER_DIM],
            "new": state[:, PLAYER_DIM:],
        }


# Most of the state is unchanged by any one action. Logits are offsets from a
# confident "stays as it is", so the loss is spent on what does change.
_UNCHANGED = 8.0


def _flag_logits(prediction: torch.Tensor, current: torch.Tensor) -> torch.Tensor:
    return prediction + (current * 2 - 1) * _UNCHANGED


def _area_logits(prediction: torch.Tensor, current: torch.Tensor) -> torch.Tensor:
    stays = torch.nn.functional.one_hot(current.clamp_min(0), AREA_CLASSES)
    return prediction + stays * _UNCHANGED


def transition_loss(
    prediction: dict[str, torch.Tensor],
    target: dict[str, torch.Tensor],
    entity_mask: torch.Tensor,
) -> tuple[torch.Tensor, dict[str, float]]:
    """Total error per transition (summed over its entities), batch mean."""
    functional = torch.nn.functional
    batch = entity_mask.shape[0]
    area = functional.cross_entropy(
        _area_logits(prediction["area"], target["current_area"])[entity_mask].float(),
        target["next_area"][entity_mask],
        reduction="sum",
    )
    present = target["next_present"] & entity_mask
    delta = functional.smooth_l1_loss(
        prediction["delta"][present].float(), target["next_delta"][present],
        reduction="sum",
    )
    flags = functional.binary_cross_entropy_with_logits(
        _flag_logits(prediction["flags"], target["current_flags"])[present].float(),
        target["next_flags"][present],
        reduction="sum",
    )
    player = functional.smooth_l1_loss(
        prediction["player"].float(), target["next_player"], reduction="sum"
    )
    new = functional.smooth_l1_loss(
        prediction["new"].float(), target["next_new"], reduction="sum"
    )
    parts = {"area": area, "delta": delta, "flags": flags, "player": player, "new": new}
    total = sum(parts.values()) / batch
    return total, {name: float(value.detach()) / batch for name, value in parts.items()}


ERROR_PARTS = ("area", "delta", "flags", "player", "new", "effect")


@torch.no_grad()
def transition_errors(
    prediction: dict[str, torch.Tensor] | None,
    target: dict[str, torch.Tensor],
    entity_mask: torch.Tensor,
    sources: torch.Tensor,
) -> torch.Tensor:
    """Absolute error per transition in game units, one column per part.

    Wrong areas and wrong keyword bits count one each; the rest is the
    absolute error in attack, health, cards, mana and so on, after rounding
    the prediction to whole units as the game has no fractions. ``None``
    scores the prediction "nothing changes", i.e. how much the action changed.

    The first five columns add up to the whole state. ``effect`` repeats the
    part that needs knowledge of the card: what happened to entities other
    than the action's own sources, and what newly appeared. Paying mana and
    the played card leaving the hand are bookkeeping and are not in it.
    """
    present = target["next_present"] & entity_mask
    positions = torch.arange(entity_mask.shape[1], device=entity_mask.device)
    other = ~(sources.unsqueeze(-1) == positions).any(1)
    entity_scale = target["next_delta"].new_tensor(ENTITY_SCALE)
    new_scale = target["next_new"].new_tensor(NEW_SCALE)
    if prediction is None:
        area_error = (
            target["current_area"].ne(target["next_area"]) & entity_mask
        ).float()
        delta = torch.zeros_like(target["next_delta"])
        flags = target["current_flags"]
        player = torch.zeros_like(target["next_player"])
        new = torch.zeros_like(target["next_new"])
    else:
        area_error = (
            _area_logits(prediction["area"], target["current_area"])
            .argmax(-1)
            .ne(target["next_area"])
            & entity_mask
        ).float()
        delta = prediction["delta"].float()
        flags = _flag_logits(prediction["flags"], target["current_flags"]).gt(0).float()
        player = prediction["player"].float()
        new = prediction["new"].float()

    def units(value: torch.Tensor, goal: torch.Tensor, scale) -> torch.Tensor:
        return ((value * scale).round() - (goal * scale).round()).abs()

    delta_error = units(delta, target["next_delta"], entity_scale).sum(-1) * present
    flag_error = (flags - target["next_flags"]).abs().sum(-1) * present
    new_error = units(new, target["next_new"], new_scale).sum(1)
    return torch.stack(
        (
            area_error.sum(1),
            delta_error.sum(1),
            flag_error.sum(1),
            units(player, target["next_player"], PLAYER_SCALE).sum(1),
            new_error,
            ((area_error + delta_error + flag_error) * other).sum(1) + new_error,
        ),
        1,
    )
