"""Choose an action by playing each candidate out in a copy of the game.

A policy that answers in one pass has to guess what the engine could simply
show it: what a card does, and what the opponent can do in reply. This policy
asks the engine. For every candidate action it forks the environment, takes
the action, lets the model finish the turn, lets the model play the opponent's
turn with what the opponent visibly has, and scores the position at the start
of its own next turn with the model's value head (or with the result, if the
game ended on the way). It then takes the candidate with the best score.

    candidate ──▶ rest of my turn ──▶ opponent's turn ──▶ value
                  (model, greedy)     (model, board only)

This is a one-step improvement of the model's own policy: nothing is learned
here and no rule about any card or mechanic is written down. With
``reply=False`` a line stops earlier, where the model would end its turn, and
is scored there.

What the copy knows. ``HearthEnv.fork`` gives the player to act a copy in which
every card that player cannot read is dealt again: the opponent's hand and
deck among themselves, the player's own deck, and the opponent's Secrets (each
a random Secret of the same class and cost); the random stream is new too. A
card the player has seen and followed since, such as a minion returned to the
opponent's hand, keeps its face. A line can therefore not show a future draw,
a card the opponent holds or which Secret is waiting, and every line is scored
from the model's own seat on what that seat can see. Two things remain that a
player at the table would not have:

* the copy is dealt from the opponent's real deck list;
* the opponent's turn is played by the model looking at the hand it was dealt
  in the copy. By default it may not play from it: it may only attack, use its
  hero power and answer choices, so its reply is a lower bound on the danger.
  With ``reply_from_hand`` it plays the dealt hand as well.

How the unread cards are dealt. By default at random from what the opponent
has left, which says a card drawn last turn is as likely to be anything as a
card held since the opening. With ``guess`` each fork is instead dealt a hand
and Secrets sampled from the model's own guess (hidden.py), place by place,
from what it has seen happen to each card. Every candidate of one decision is
tried in forks with the same seeds and the same guesses, so candidates are
compared on the same draws and against the same supposed hand.
"""

from __future__ import annotations

import random
from collections.abc import Sequence
from typing import Any

import torch

from .distribution import policy_logits
from .hidden import sample_faces
from .policies import ModelPolicy
from .tensorize import collate, move_batch

# What a player can do without revealing or needing a card from hand.
BOARD_KINDS = frozenset({"attack", "use_hero_power", "use_location", "end_turn", "choose"})


def _same_but_position(action: dict[str, Any]) -> tuple:
    """Actions that differ only in where a minion is placed count as one."""
    return (
        "play_card" if action["kind"] == "play_card_at" else action["kind"],
        tuple(action.get("sources") or ()),
        action.get("target"),
        action.get("card_action"),
        action.get("choice_index"),
    )


def lookahead_label(
    decision: dict[str, Any], record: dict[str, Any], *, tolerance: float = 0.02
) -> tuple[int, tuple[int, ...]] | None:
    """A recorded lookahead as an expert label: (action, acceptable actions).

    Acceptable are the candidates scored within ``tolerance`` of the best,
    together with their other placements, which were not tried separately.
    ``None`` when every candidate is acceptable: the lookahead then says
    nothing about this decision.
    """
    scores = {int(index): score for index, score in record["scores"].items()}
    best = max(scores.values())
    good = {index for index, score in scores.items() if score >= best - tolerance}
    if len(good) == len(scores):
        return None
    actions = decision["actions"]
    keys = {_same_but_position(actions[index]) for index in good}
    acceptable = tuple(
        int(a["index"]) for a in actions if _same_but_position(a) in keys
    )
    return int(record["choice"]), acceptable


class _Line:
    """One candidate being played out in its own fork."""

    __slots__ = ("candidate", "env", "decision", "steps", "value")

    def __init__(self, candidate: int, env: Any) -> None:
        self.candidate = candidate
        self.env = env
        self.decision = env.decision
        self.steps = 0
        self.value: float | None = None

    def step(self, action: int, seat: int) -> None:
        transition = self.env.step(action)
        self.steps += 1
        self.decision = transition["next"]
        if self.decision is None:
            # A game that hit the step limit has no result; call it even.
            self.value = float(transition["rewards"][seat])


class LookaheadPolicy:
    """Wraps a ``ModelPolicy``; bound to its environment like the Rust bot."""

    def __init__(
        self,
        base: ModelPolicy,
        *,
        candidates: int = 12,
        samples: int = 1,
        margin: float = 0.0,
        reply: bool = True,
        reply_from_hand: bool = False,
        guess: bool = False,
        label_rate: float | None = None,
        follow: bool = False,
        max_steps: int = 64,
        seed: int = 0,
    ) -> None:
        if candidates < 2 or samples < 1 or max_steps < 1 or margin < 0:
            raise ValueError("invalid lookahead settings")
        if label_rate is not None and not 0.0 <= label_rate <= 1.0:
            raise ValueError("label_rate must be between 0 and 1")
        if follow and label_rate is None:
            raise ValueError("follow belongs to a label rate; without one every decision is looked ahead")
        self.base = base
        self.env = None
        self.candidates = candidates
        self.samples = samples
        self.margin = margin
        # Without the reply a line stops where the model would end its own
        # turn and is scored there. Ending the turn at once can then only be
        # compared when it is what the model would do anyway.
        self.reply = reply
        # The opponent of a fork holds a hand dealt for the fork, so letting
        # the model play it shows one reply the real opponent might have.
        # One hand is one guess: use several ``samples`` with it.
        self.reply_from_hand = reply_from_hand
        # Without a guess a fork deals the opponent's unread cards at random
        # from what they have left. With one, each fork is dealt a hand and
        # Secrets sampled from the model's own reading of the table (see
        # hidden.py), so the replies it shows are the likelier ones.
        if guess and not base.model.config.hidden_cards:
            raise ValueError("guess needs a model that guesses face-down cards")
        self.guess = guess
        # With a label rate the wrapped policy acts, as it would alone, and
        # this share of its decisions is also looked ahead and recorded. That
        # is how training gets the engine's answer for states the learner
        # itself reaches, without changing how the learner explores.
        self.label_rate = label_rate
        # With ``follow`` a decision that was looked ahead is also played the
        # way the engine showed. The games are then the lookahead's games, so
        # the outcomes a value head learns from are those of the player that
        # will later be scored with it. Such a step is recorded as not sampled:
        # it carries no policy-gradient signal, only a label and a return.
        self.follow = follow
        self.max_steps = max_steps
        self.rng = random.Random(seed)
        self.last_behavior = None
        self.last_diagnostics: dict[str, float] = {}
        self.last_lookahead: dict[str, Any] | None = None
        self.last_encoding: bytes | None = None

    @torch.no_grad()
    def _forward(
        self, items: Sequence[tuple[dict[str, Any], Sequence[str]]], faces: bool = False
    ):
        """Masked policy logits and actor-relative values for several decisions.

        With ``faces`` also the guess for each decision's face-down cards.
        """
        model, tensorizer = self.base.model, self.base.tensorizer
        model.eval()
        batch = move_batch(
            collate([tensorizer.encode(decision, deck) for decision, deck in items]),
            self.base.device,
        )
        logits, values, prediction = model.evaluate(batch, faces=faces)
        logits = policy_logits(logits, batch)
        return (logits, values, prediction["faces"].cpu()) if faces else (logits, values)

    def _candidates(self, decision: dict[str, Any], logits: torch.Tensor) -> list[int]:
        ranked = sorted(
            (a for a in decision["actions"] if a["kind"] != "concede"),
            key=lambda a: -float(logits[a["index"]]),
        )
        seen, chosen = set(), []
        for action in ranked:
            key = _same_but_position(action)
            if key in seen:
                continue
            seen.add(key)
            if len(chosen) < self.candidates or action["kind"] == "end_turn":
                chosen.append(int(action["index"]))
        return chosen

    def choose(self, decision: dict[str, Any], self_deck: Sequence[str]) -> int:
        if self.env is None:
            raise RuntimeError("lookahead must be bound to its rollout environment")
        self.last_lookahead = None
        self.last_encoding = None
        if self.label_rate is None:
            return self._look(decision, self_deck)[0]
        action = self.base.choose(decision, self_deck)
        self.last_behavior = self.base.last_behavior
        self.last_encoding = self.base.last_encoding
        self.last_diagnostics = self.base.last_diagnostics
        if self.rng.random() < self.label_rate:
            choice, logits = self._look(decision, self_deck)
            if self.follow and self.last_lookahead is not None and self.last_behavior:
                action = choice
                self.last_behavior = {
                    **self.last_behavior,
                    "log_probability": float(logits.log_softmax(0)[choice]),
                    "sampled": False,
                }
        return action

    def _look(
        self, decision: dict[str, Any], self_deck: Sequence[str]
    ) -> tuple[int, torch.Tensor]:
        """The chosen action and the model's own logits for this decision."""
        seat = int(decision["actor_seat"])
        if self.guess:
            logits, values, faces = self._forward([(decision, self_deck)], faces=True)
        else:
            logits, values = self._forward([(decision, self_deck)])
        logits = logits[0]
        candidates = self._candidates(decision, logits)
        greedy = candidates[0]
        kind = lambda index: decision["actions"][index]["kind"]
        if not self.reply:
            candidates = [c for c in candidates if kind(c) != "end_turn" or c == greedy]
        if decision["observation"]["phase"] == "mulligan" or len(candidates) < 2:
            # A new hand is all draws: a fork cannot say which keep is better.
            return greedy, logits

        decks = self.env.match_config["decks"]
        turn = decision["observation"]["turn"]
        seeds = [self.rng.randrange(2**63) for _ in range(self.samples)]
        # One guess per seed: every candidate meets the same supposed hand.
        guesses = [
            sample_faces(decision, faces[0], random.Random(fork_seed))
            if self.guess
            else ()
            for fork_seed in seeds
        ]
        lines = []
        for candidate in candidates:
            for fork_seed, guessed in zip(seeds, guesses, strict=True):
                line = _Line(candidate, self.env.fork(fork_seed, guessed))
                if kind(candidate) == "end_turn" and not self.reply:
                    line.value = float(values[0])
                else:
                    line.step(candidate, seat)
                lines.append(line)

        self._finish(lines, seat, turn, decks)
        scores = {
            candidate: sum(l.value for l in lines if l.candidate == candidate) / self.samples
            for candidate in candidates
        }
        # Candidates are in the model's order of preference, so ties keep it.
        best = max(candidates, key=lambda c: scores[c])
        choice = best if scores[best] > scores[greedy] + self.margin else greedy
        self.last_lookahead = {
            "greedy": greedy,
            "steps": sum(line.steps for line in lines),
            "choice": choice,
            "scores": {str(c): round(scores[c], 4) for c in candidates},
        }
        return choice, logits

    def _finish(self, lines, seat, turn, decks):
        """Roll out candidate continuations to a common actor-relative horizon."""
        while True:
            active = [line for line in lines if line.value is None]
            if not active:
                break
            out_logits, out_values = self._forward(
                [(l.decision, decks[int(l.decision["actor_seat"])]) for l in active]
            )
            for row, line in enumerate(active):
                mine = int(line.decision["actor_seat"]) == seat
                actions = line.decision["actions"]
                action = max(
                    (
                        int(a["index"])
                        for a in actions
                        if a["kind"] != "concede"
                        and (mine or self.reply_from_hand or a["kind"] in BOARD_KINDS)
                    ),
                    key=lambda i: float(out_logits[row, i]),
                )
                # A line is only ever scored from the model's own seat, on
                # what that seat can see.
                if mine and (
                    line.decision["observation"]["turn"] != turn
                    or line.steps >= self.max_steps
                    or (actions[action]["kind"] == "end_turn" and not self.reply)
                ):
                    line.value = float(out_values[row])
                else:
                    line.step(action, seat)
