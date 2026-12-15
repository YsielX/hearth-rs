"""Propose multi-action turns, then score them in fresh hidden worlds."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .lookahead import LookaheadPolicy, _Line


@dataclass(eq=False)
class _Node:
    env: Any
    value: float = 0.0
    logits: Any = None
    children: dict[int, _Node] = field(default_factory=dict)
    best: int | None = None

    def backup(self):
        """Select a proposed continuation. This estimate never becomes a label."""
        if self.children:
            for child in self.children.values():
                child.backup()
            self.best = max(self.children, key=lambda i: self.children[i].value)
            self.value = self.children[self.best].value


def _pressure(node):
    """A second beam for tactical threats. Never used to score a line."""
    d = node.env.decision
    obs = d["observation"]
    face = obs["opponent"]["hero"]
    entities = {e["entity"]: e for e in obs["entities"]}
    hero = entities[face]
    remaining = hero["max_health"] + hero["armor"] - hero["damage"]
    ready = {
        a["sources"][0]
        for a in d["actions"]
        if a["kind"] == "attack" and a["target"] == face
    }
    damage = 0
    for index in ready:
        attacker = entities[index]
        swings = 1
        if "windfury" in attacker["keywords"] and not attacker["attacks_this_turn"]:
            swings = 2
        damage += swings * attacker["attack"]
    mana = obs["self_player"]["mana"]
    # A playable charge minion can contribute even after returning to hand.
    # Treat this as potential only. Secrets, taunts and other effects still
    # resolve in the engine before any value is used for learning.
    playable = {
        a["sources"][0]
        for a in d["actions"]
        if a["kind"] in ("play_card", "play_card_at") and a["sources"]
    }
    damage += 0.5 * max(
        (
            entities[i]["attack"]
            for i in playable
            if "charge" in entities[i]["keywords"]
        ),
        default=0,
    )
    return damage - remaining, -remaining, mana


def _frontier(nodes, width):
    # Alternate value and pressure. Stable ordering breaks ties by prior.
    by_value = sorted(nodes, key=lambda n: n.value, reverse=True)
    # Different play orders frequently lead to the same threat and mana.
    # Reserve tactical slots for different outcomes before filling by value.
    threats = {}
    for node in by_value:
        threats.setdefault(_pressure(node), node)
    by_pressure = [threats[key] for key in sorted(threats, reverse=True)]
    unique = dict.fromkeys(n for pair in zip(by_value, by_pressure) for n in pair)
    unique.update(dict.fromkeys(by_value))
    return list(unique)[:width]


class SequencePolicy(LookaheadPolicy):
    """Search own prefixes, then validate with the standard lookahead horizon.

    Budget bounds proposal steps. Each compared action additionally receives
    the same number of independent validation rollouts, even when a proposal
    appeared to win. Only a matching public decision can reuse a plan.
    """

    def __init__(
        self,
        base,
        *,
        width=6,
        depth=6,
        budget=256,
        samples=1,
        candidates=12,
        seed=0,
        reply_from_hand=False,
    ):
        super().__init__(
            base,
            seed=seed,
            candidates=candidates,
            samples=samples,
            reply_from_hand=reply_from_hand,
        )
        if min(width, depth, budget) < 1:
            raise ValueError("positive sequence width, depth and budget required")
        self.width, self.depth, self.budget = width, depth, budget
        self.plan = []

    def _propose(self, root, seat, turn, deck):
        frontier = [root]
        steps = 0
        for _ in range(self.depth):
            pending = []
            won = False
            for node in frontier:
                decision = node.env.decision
                seed = self.rng.randrange(2**63)
                for index in self._candidates(decision, node.logits):
                    if decision["actions"][index]["kind"] == "end_turn":
                        node.children[index] = _Node(None, node.value)
                    elif steps < self.budget:
                        fork = node.env.fork(seed)
                        result = fork.step(index)
                        steps += 1
                        d = result["next"]
                        if d is None:
                            reward = float(result["rewards"][seat])
                            node.children[index] = _Node(None, reward)
                            won |= reward == 1
                        elif (
                            d["actor_seat"] == seat and d["observation"]["turn"] == turn
                        ):
                            child = _Node(fork)
                            node.children[index] = child
                            pending.append(child)
                        else:
                            node.children[index] = _Node(None, node.value)
            if not pending:
                break
            logits, values = self._forward([(n.env.decision, deck) for n in pending])
            for i, child in enumerate(pending):
                child.value = float(values[i])
                child.logits = logits[i]
            if won or steps >= self.budget:
                break
            frontier = _frontier(pending, self.width)
        root.backup()
        return steps

    def _validate(self, node, seat, turn):
        seeds = [self.rng.randrange(2**63) for _ in range(self.samples)]
        lines = []
        reached = set()
        for index, child in node.children.items():
            for seed in seeds:
                line = _Line(index, node.env.fork(seed))
                line.step(index, seat)
                follow = child
                # No continuation may depend on a card observed only in
                # proposal. On divergence the greedy policy takes over.
                while follow.best is not None and line.decision == follow.env.decision:
                    reached.add(follow)
                    line.step(follow.best, seat)
                    follow = follow.children[follow.best]
                lines.append(line)
        self._finish(lines, seat, turn, node.env.match_config["decks"])
        scores = {
            i: [line.value for line in lines if line.candidate == i]
            for i in node.children
        }
        return scores, reached, sum(line.steps for line in lines)

    def search(self, decision, deck, *, labels=False):
        if self.env is None or decision != self.env.decision:
            raise ValueError("sequence search needs the environment for this decision")
        self.plan = []
        self.last_lookahead = None
        logits, values = self._forward([(decision, deck)])
        candidates = self._candidates(decision, logits[0])
        if decision["observation"]["phase"] == "mulligan" or len(candidates) < 2:
            return candidates[0], []
        seat, turn = decision["actor_seat"], decision["observation"]["turn"]
        node = _Node(self.env, float(values[0]), logits[0])
        steps = self._propose(node, seat, turn, deck)
        records = []
        while node.children:
            outcomes, reached, cost = self._validate(node, seat, turn)
            steps += cost
            scores = {i: sum(group) / len(group) for i, group in outcomes.items()}
            choice = max(scores, key=scores.get)
            if not records:
                self.last_lookahead = {
                    "greedy": candidates[0],
                    "choice": choice,
                    "scores": {str(i): q for i, q in scores.items()},
                    "proposal_steps": steps - cost,
                }
            records.append(
                {"decision": node.env.decision, "choice": choice, "outcomes": outcomes}
            )
            node = node.children[choice]
            if node not in reached:
                break
            if not labels:
                while node in reached:
                    self.plan.append((node.env.decision, node.best))
                    node = node.children[node.best]
                break
        self.last_lookahead["steps"] = steps
        return records[0]["choice"], records

    def choose(self, decision, self_deck):
        if self.plan and self.plan[0][0] == decision:
            self.last_lookahead = None
            return self.plan.pop(0)[1]
        return self.search(decision, self_deck)[0]
