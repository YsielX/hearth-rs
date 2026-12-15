"""Expert iteration with turn-level improvement and public prefix targets."""

from __future__ import annotations

from dataclasses import dataclass, field
from random import Random
from statistics import mean, stdev

import torch

from . import rollout
from .combo_curriculum import digest, replay, seed
from .sequence import SequencePolicy, _Node


@dataclass(frozen=True)
class Budget:
    width: int = 6
    depth: int = 8
    candidates: int = 12
    budget: int = 192
    plans: int = 5
    samples: int = 3
    horizon: int = 3


def proposals(env, expert, deck, limit):
    """Keep several continuations, including alternatives with the same first move.

    The existing search supplies proposals only. Leaf values never become
    targets. Each proposal will be completed and scored on fresh deals.
    """
    d = env.decision
    logits, values = expert._forward([(d, deck)])
    root = _Node(env, float(values[0]), logits[0])
    steps = expert._propose(root, d["actor_seat"], d["observation"]["turn"], deck)
    paths = []

    def walk(node, path):
        if not node.children:
            paths.append((node.value, path))
            return
        key = digest(node.env.decision)
        for move, child in node.children.items():
            walk(child, (*path, (key, move)))

    walk(root, ())
    ranked = sorted(paths, key=lambda z: z[0], reverse=True)
    # A line can differ at any depth. Keep high-value paths as well as
    # alternatives that spend the first action differently.
    chosen = [p for _, p in ranked[: max(1, limit // 2)] if p]
    first = {p[0] for p in chosen}
    for _, p in ranked:
        if p and p[0] not in first:
            first.add(p[0])
            chosen.append(p)
    chosen.extend(p for _, p in ranked if p)
    # Empty plan means greedy student through end turn (the paired control).
    return [(), *list(dict.fromkeys(chosen))[:limit]], steps


@dataclass
class Line:
    env: object
    plan: tuple
    trace: list = field(default_factory=list)
    score: float | None = None
    won_now: bool = False
    diverged: bool = False
    steps: int = 0


def complete(lines, expert, match, seat, turn, max_actions=128):
    """Finish our whole turn followed by a full reply in each sampled world."""
    while active := [l for l in lines if l.score is None]:
        if any(l.steps >= max_actions for l in active):
            return False
        items = [
            (l.env.decision, match["decks"][l.env.decision["actor_seat"]])
            for l in active
        ]
        logits, values = expert._forward(items)
        for line, (d, _), row, value in zip(active, items, logits, values, strict=True):
            mine = d["actor_seat"] == seat
            if mine and d["observation"]["turn"] != turn:
                line.score = float(value)
                continue
            greedy = max(
                (a["index"] for a in d["actions"] if a["kind"] != "concede"),
                key=lambda i: float(row[i]),
            )
            move = greedy
            own = mine and d["observation"]["turn"] == turn
            if own:
                h = digest(d)
                if not line.diverged and len(line.trace) < len(line.plan):
                    expected, choice = line.plan[len(line.trace)]
                    if h == expected:
                        move = choice
                    else:
                        # A draw or opponent secret changed the information set.
                        # Never force any later index after that point.
                        line.diverged = True
                line.trace.append((h, move, greedy, d))
            tr = line.env.step(move)
            line.steps += 1
            if tr["truncated"]:
                return False
            if tr["next"] is None:
                line.score = float(tr["rewards"][seat])
                line.won_now = own and line.score == 1
    return True


def select(lines):
    """Prefer a verified current-turn win, even if the student wins later too."""
    for i, group in enumerate(lines):
        if all(l.won_now for l in group):
            return i, True
    averages = [mean(l.score for l in group) for group in lines]
    i = max(range(len(lines)), key=averages.__getitem__)
    if i == 0:
        return None, False
    gains = [a.score - b.score for a, b in zip(lines[i], lines[0], strict=True)]
    if mean(gains) <= max(0.02, stdev(gains) / len(gains) ** 0.5):
        return None, False
    return i, False


def common_steps(group):
    """Only decisions reached identically in every independent validation."""
    for rows in zip(*(l.trace for l in group)):
        key = rows[0][:2]
        if any(r[:2] != key for r in rows):
            break
        yield rows[0]


def improve(env, actor, match, rng, opt):
    d = env.decision
    seat = d["actor_seat"]
    turn = d["observation"]["turn"]
    deck = match["decks"][seat]
    expert = SequencePolicy(
        actor,
        seed=seed(rng),
        width=opt.width,
        depth=opt.depth,
        budget=opt.budget,
        candidates=opt.candidates,
    )
    plans, steps = proposals(env, expert, deck, opt.plans)
    seeds = rng.sample(range(2**60), opt.samples)
    groups = [[Line(env.fork(s), plan) for s in seeds] for plan in plans]
    lines = [l for group in groups for l in group]
    if not complete(lines, expert, match, seat, turn):
        return None
    index, immediate = select(groups)
    samples = []
    if index is not None:
        group = groups[index]
        for h, move, greedy, observed in common_steps(group):
            samples.append(
                {"hash": h, "action": move, "greedy": greedy, "decision": observed}
            )
    return {
        "seeds": seeds,
        "search_steps": steps,
        "validation_steps": sum(l.steps for l in lines),
        "plans": [[i for _, i in p] for p in plans],
        "scores": [[l.score for l in g] for g in groups],
        "turn_wins": [sum(l.won_now for l in g) for g in groups],
        "divergences": sum(l.diverged for l in lines),
        "best": index,
        "immediate": immediate,
        "steps": samples,
    }


def clock(env, actor, match, active, horizon, limit=180):
    """Outcome with the passive seat ending every turn, including the root.

    Class 0 means no win by the horizon. Count only the attacker's own
    turns, including its current one. A cutoff produces no supervision.
    """
    turns = 0
    last = None
    for _ in range(limit):
        d = env.decision
        seat = d["actor_seat"]
        turn = d["observation"]["turn"]
        if seat == active and last != turn:
            if turns == horizon:
                return 0
            last = turn
            turns += 1
        end = next((a["index"] for a in d["actions"] if a["kind"] == "end_turn"), None)
        # Forced choices must still be resolved when passing is impossible.
        idx = (
            end
            if seat != active and end is not None
            else actor.choose(d, match["decks"][seat])
        )
        tr = env.step(idx)
        if tr["truncated"]:
            return -1
        if tr["next"] is None:
            if tr["rewards"][active] != 1:
                return 0
            return max(1, turns)
    return -1


def play_game(env, actor, match, rng, mode, focus):
    """Fresh student self-play. Broaden access to hands without inventing cards."""
    init = seed(rng)
    d = env.reset(seed=init, match_config=match)
    history = []
    roots = []
    turns = []
    # In a fraction of games sample early passes, keeping more cards in hand.
    # This changes only the distribution of starts, never a reward or a label.
    opening = rng.randint(5, 11) if mode == "reserve" else 0
    while d:
        seat = d["actor_seat"]
        o = d["observation"]
        turn = o["turn"]
        if o["phase"] != "mulligan" and (not turns or turns[-1][1] != turn):
            turns.append((seat, turn))
            if turn > opening and len(d["actions"]) > 2:
                roots.append((len(history), seat, turn, len(turns) - 1))
        move = None
        if turn <= opening and opening and rng.random() < 0.7:
            move = next(
                (a["index"] for a in d["actions"] if a["kind"] == "end_turn"), None
            )
        if move is None:
            if rng.random() < 0.05:
                move = rng.choice(
                    [a["index"] for a in d["actions"] if a["kind"] != "concede"]
                )
            else:
                move = actor.choose(d, match["decks"][seat])
        history.append(move)
        tr = env.step(move)
        d = tr["next"]
    if tr["truncated"] or not roots:
        return None
    # Search a late position AND an earlier decision in the same game.
    # Eligible focus roots must belong to the selected deck, not its opponent.
    primary = [r for r in roots if r[1] == focus] or roots
    # The game's final turn is usually a win the student already sees.
    # Also revisit the turns immediately BEFORE that opportunity.
    back = rng.choice((0, 1, 2) if focus is None else (0, 0, 1))
    selected = [primary[max(0, len(primary) - 1 - back)]]
    earlier = [r for r in primary if r[0] < selected[0][0]]
    if not earlier:
        earlier = [r for r in roots if r[0] < selected[0][0]]
    if earlier:
        selected.append(rng.choice(earlier))
    return init, history, turns, tr["rewards"], selected


def outcome_time(turns, seat, reward, horizon):
    """Actual self-play time to win or loss measured in winner's turns."""
    if not reward:
        return 0
    winner = seat if reward > 0 else 1 - seat
    distance = max(1, sum(s == winner for s, _ in turns))
    if distance > horizon:
        return 0
    return distance if reward > 0 else horizon + distance


@torch.no_grad()
def collect(job):
    path, key, match, mode, focus, opt = job
    rng = Random(key)
    env = rollout._WORKER_ENV
    actor = rollout._policy({"kind": "model", "checkpoint": path}, key)
    if actor.model.config.turn_horizon != opt.horizon:
        raise ValueError("incompatible turn clocks")
    game = {"mode": mode, "match": match, "key": key, "focus": focus, "roots": []}
    try:
        episode = play_game(env, actor, match, rng, mode, focus)
        if episode is None:
            return game
        init, history, turns, rewards, roots = episode
        game.update(seed=init, history=history, rewards=rewards)
        for j, seat, turn, t in roots:
            d = replay(env, match, init, history[:j])
            assert d["actor_seat"] == seat and d["observation"]["turn"] == turn
            result = improve(env, actor, match, rng, opt)
            if result is None:
                continue
            clock_seed = seed(rng)
            clocks = [
                clock(env.fork(clock_seed), actor, match, s, opt.horizon)
                for s in (seat, 1 - seat)
            ]
            clocks.append(outcome_time(turns[t:], seat, rewards[seat], opt.horizon))
            result.update(
                at=j, seat=seat, turn=turn, clock_seed=clock_seed, clocks=clocks
            )
            # Even when all plans tie, the root gets genuine self-play value
            # and auxiliary supervision. Never force an arbitrary tied action.
            if not result["steps"]:
                result["steps"] = [
                    {"hash": digest(d), "action": None, "greedy": None, "decision": d}
                ]
            for step in result["steps"]:
                observed = step.pop("decision")
                if (
                    observed["actor_seat"] != seat
                    or observed["observation"]["turn"] != turn
                ):
                    raise ValueError("prefix crosses a turn boundary")
                step["packed"] = actor.tensorizer.pack(
                    actor.tensorizer.encode(observed, match["decks"][seat])
                )
            if result["steps"][0]["hash"] != digest(d):
                raise ValueError("validation changed public root")
            game["roots"].append(result)
        return game
    except RuntimeError as exc:
        if not any(
            s in str(exc) for s in ("script error:", "effect resolution exceeded")
        ):
            raise
        return {"mode": mode, "key": key, "error": str(exc), "roots": []}
