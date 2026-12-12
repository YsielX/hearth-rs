"""Face-down cards as part of the state, and a head that guesses their faces.

The environment lists every card the player can point at but not read: each
place in the opponent's hand, each of their Secrets, and any card in a deck
whose face the player happens to know (``observation["hidden"]``). Each entry
says what the player saw happen to that card: where it lies, since which turn,
whether it was drawn or made, which card drew or made it, and its face if the
player once saw it and has followed it since.

    hidden entry ──▶ token ──▶ state encoder ──▶ ┬─▶ summary added to the context
                                                 └─▶ FaceHead ──▶ which card?

A token reads the whole table, but the table does not read the tokens: face-up
entities attend only to each other, exactly as without this module, and what
the tokens found reaches the policy and the value through one projection that
starts at zero. A model given these inputs therefore starts out playing
exactly as it did before, and learns from there what the tokens are worth.

``FaceHead`` scores each unread place against the cards of the opponent's deck
list and against "some other card" (one made during the game, for instance).
It is trained on the true faces, which only training may read
(``HearthEnv.hidden_faces``); a policy never receives them. The list it chooses
from is ``decision["opponent_deck"]``: knowing the opponent's list is an
assumption of the lookahead that uses these guesses, not something the table
shows, so the list is an input of this head alone and never of the policy.
"""

from __future__ import annotations

import random
from collections import Counter
from collections.abc import Sequence
from typing import Any

import torch
from torch import nn

AREAS = ("hand", "secret", "deck")
# is a face-down card; area (3); whose; position; face known; made, not drawn;
# its source was seen; turns it has lain there
STATE_DIM = 10
# copies in the list; copies seen leaving; copies that can still be face down
CANDIDATE_DIM = 3
# Column 0 of the head's output: a card that is not on the opponent's list.
OTHER = 0


def candidates(decision: dict[str, Any]) -> list[str]:
    """The distinct cards of the opponent's list, in the head's column order."""
    return sorted(set(decision.get("opponent_deck") or ()))


def remaining(decision: dict[str, Any]) -> dict[str, int]:
    """How many copies of each listed card the player has not yet seen go.

    Counted from the opponent's public history. A card seen twice, played and
    then played again after returning to hand, is counted as two copies, so
    this is a floor, not a count.
    """
    listed = Counter(decision.get("opponent_deck") or ())
    history = decision["observation"]["opponent"].get("history", {})
    gone = Counter(history.get("cards_played", ())) + Counter(
        history.get("discarded_cards", ())
    )
    return {card: max(copies - gone[card], 0) for card, copies in listed.items()}


def augment(tensorizer: Any, decision: dict[str, Any], out: dict[str, torch.Tensor]) -> None:
    cfg, catalog = tensorizer.config, tensorizer.catalog
    obs = decision["observation"]
    hidden = obs.get("hidden", [])
    names = candidates(decision)
    if len(hidden) > cfg.max_hidden or len(names) > cfg.max_deck_cards:
        raise ValueError("face-down card capacity exceeded; increase max_hidden")
    turn = int(obs.get("turn", 0))
    out["hidden_cards"] = torch.zeros(cfg.max_hidden, dtype=torch.long)
    out["hidden_sources"] = torch.zeros(cfg.max_hidden, dtype=torch.long)
    out["hidden_state"] = torch.zeros(cfg.max_hidden, STATE_DIM)
    out["hidden_mask"] = torch.zeros(cfg.max_hidden, dtype=torch.bool)
    for i, card in enumerate(hidden):
        # An unread face is padding, not "unknown card": it adds nothing.
        if card.get("card_id"):
            out["hidden_cards"][i] = catalog.index(card["card_id"])
        if card.get("source_card_id"):
            out["hidden_sources"][i] = catalog.index(card["source_card_id"])
        since = card.get("since_turn")
        out["hidden_state"][i] = torch.tensor(
            [
                1.0,
                *(float(card["area"] == area) for area in AREAS),
                1.0 if card["controller"] == "self_player" else -1.0,
                float(card.get("position", 0)) / 10,
                float(bool(card.get("card_id"))),
                float(bool(card.get("created"))),
                float(bool(card.get("source_card_id"))),
                min(turn - (since or 0), 20) / 20,
            ]
        )
        out["hidden_mask"][i] = True
    left = remaining(decision)
    listed = Counter(decision.get("opponent_deck") or ())
    out["hidden_candidates"] = torch.zeros(cfg.max_deck_cards, dtype=torch.long)
    out["hidden_candidate_state"] = torch.zeros(cfg.max_deck_cards, CANDIDATE_DIM)
    out["hidden_candidate_mask"] = torch.zeros(cfg.max_deck_cards, dtype=torch.bool)
    for j, name in enumerate(names):
        out["hidden_candidates"][j] = catalog.index(name)
        out["hidden_candidate_state"][j] = torch.tensor(
            [listed[name] / 2, (listed[name] - left[name]) / 2, left[name] / 2]
        )
        out["hidden_candidate_mask"][j] = True


def face_targets(
    config: Any, decision: dict[str, Any], faces: Sequence[str]
) -> torch.Tensor:
    """The head's column for each face-down card; -1 where nothing is asked.

    Nothing is asked where the player already knows the face, or for a card in
    a deck, whose place the head is not meant to fill.
    """
    hidden = decision["observation"].get("hidden", [])
    if len(faces) != len(hidden):
        raise ValueError("one true face is needed for each face-down card")
    column = {name: j + 1 for j, name in enumerate(candidates(decision))}
    targets = torch.full((config.max_hidden,), -1, dtype=torch.long)
    for i, (card, face) in enumerate(zip(hidden, faces, strict=True)):
        if not card.get("card_id") and card["area"] != "deck":
            targets[i] = column.get(face, OTHER)
    return targets


class FaceHead(nn.Module):
    """Scores each face-down place against each card it could be."""

    def __init__(self, hidden: int) -> None:
        super().__init__()
        self.place = nn.Sequential(
            nn.Linear(hidden * 3, hidden), nn.GELU(), nn.Linear(hidden, hidden)
        )
        self.candidate = nn.Linear(hidden, hidden)
        self.candidate_state = nn.Linear(CANDIDATE_DIM, hidden)
        self.other = nn.Linear(hidden, 1)

    def forward(
        self,
        places: torch.Tensor,
        context: torch.Tensor,
        cards: torch.Tensor,
        card_state: torch.Tensor,
        card_mask: torch.Tensor,
    ) -> torch.Tensor:
        """Logits ``[batch, places, 1 + cards]``; column 0 is "another card"."""
        query = self.place(
            torch.cat(
                (places, context.unsqueeze(1).expand(-1, places.shape[1], -1)), -1
            )
        )
        keys = self.candidate(cards) + self.candidate_state(card_state)
        scores = query @ keys.transpose(1, 2) / keys.shape[-1] ** 0.5
        scores = scores.masked_fill(
            ~card_mask.unsqueeze(1), torch.finfo(scores.dtype).min
        )
        return torch.cat((self.other(query), scores), -1)


def face_loss(
    logits: torch.Tensor, targets: torch.Tensor
) -> tuple[torch.Tensor, dict[str, float]]:
    """Mean cross-entropy over the places that were asked, and how it did."""
    asked = targets.ge(0)
    count = int(asked.sum())
    if not count:
        return logits.sum() * 0, {"places": 0, "correct": 0, "other": 0}
    chosen, wanted = logits[asked].float(), targets[asked]
    loss = torch.nn.functional.cross_entropy(chosen, wanted)
    return loss, {
        "places": count,
        "correct": int(chosen.argmax(-1).eq(wanted).sum()),
        "other": int(wanted.eq(OTHER).sum()),
    }


def proportional_loss(decision: dict[str, Any], faces: Sequence[str]) -> list[float]:
    """What dealing from the remaining cards would score, place by place.

    Each place is guessed in proportion to the copies of each listed card not
    yet seen to leave, which is what a fork without guesses does. A face that
    is not on the list cannot be guessed that way; it is charged the same as a
    uniform guess over the list.
    """
    left = remaining(decision)
    total = sum(left.values())
    losses = []
    for card, face in zip(decision["observation"].get("hidden", []), faces, strict=True):
        if card.get("card_id") or card["area"] == "deck":
            continue
        probability = left.get(face, 0) / total if total else 0.0
        losses.append(
            -torch.log(torch.tensor(probability or 1.0 / max(len(left), 1))).item()
        )
    return losses


def with_hidden_cards(model: Any, catalog: Any) -> Any:
    """``model`` with face-down card tokens and a face head added.

    Every weight the model had is kept. The new model plays exactly as the
    old one until training moves the projection that starts at zero.
    """
    from dataclasses import replace

    from .model import HearthQNetwork

    if model.config.hidden_cards:
        return model
    extended = HearthQNetwork(catalog, replace(model.config, hidden_cards=True))
    result = extended.load_state_dict(model.state_dict(), strict=False)
    added = ("hidden_state.", "hidden_source.", "hidden_context.", "face_head.")
    if result.unexpected_keys or not all(
        key.startswith(added) for key in result.missing_keys
    ):
        raise ValueError(
            f"cannot extend this model: missing={result.missing_keys}, "
            f"unexpected={result.unexpected_keys}"
        )
    return extended


def sample_faces(
    decision: dict[str, Any], logits: torch.Tensor, rng: random.Random
) -> list[tuple[int, str]]:
    """One guess for each unread place: ``(entity reference, card)`` pairs.

    Places are filled one after another, and a card whose copies are used up,
    by what the player has seen or by the guesses already made, is not guessed
    again. A place for which the head says "another card" is left without a
    guess, for the fork to deal as it would have.
    """
    names = candidates(decision)
    left = remaining(decision)
    hidden = decision["observation"].get("hidden", [])
    for card in hidden:
        if card.get("card_id") in left and card["controller"] == "opponent":
            left[card["card_id"]] = max(left[card["card_id"]] - 1, 0)
    guesses = []
    for i, card in enumerate(hidden):
        if card.get("card_id") or card["area"] == "deck":
            continue
        weights = torch.softmax(logits[i, : 1 + len(names)].float(), 0).tolist()
        for j, name in enumerate(names):
            if not left[name]:
                weights[j + 1] = 0.0
        if sum(weights) <= 0:
            continue
        choice = rng.choices(range(len(weights)), weights)[0]
        if choice != OTHER:
            left[names[choice - 1]] -= 1
            guesses.append((int(card["entity"]), names[choice - 1]))
    return guesses
