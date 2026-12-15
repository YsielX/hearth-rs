"""Worker tasks for open-pool exploration and strictly legal curriculum data."""

from __future__ import annotations

import hashlib
import json
import random
from dataclasses import dataclass
from pathlib import Path

import torch

from . import rollout
from .exploration import (
    ACTION,
    HORIZON,
    STATE,
    Dynamics,
    Sketch,
    diverse_indices,
    offer_groups,
    transitions,
)
from .lookahead import LookaheadPolicy


@dataclass(frozen=True)
class Options:
    depth: int = 9
    width: int = 4
    branches: int = 5
    budget: int = 110
    mana: int = 14
    samples: int = 3
    checks: int = 3


def digest(d):
    """Observable decision, independent of the per-process decision counter."""
    key = (d["actor_seat"], d["observation"], d["actions"])
    return hashlib.sha256(
        json.dumps(key, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def seed(rng):
    return rng.randrange(2**63)


def replay(env, match, initial, prefix):
    env.reset(seed=initial, match_config=match)
    for index in prefix:
        if not env.step(index)["next"]:
            raise ValueError("premature terminal in a saved prefix")
    return env.decision


def pack_examples(samples):
    if not samples:
        return torch.empty(0, 2 * STATE + ACTION * HORIZON)
    return torch.stack([torch.cat(row) for row in samples])


def select_actions(d, state, sketch, world, rng, n, logits=None):
    """Mix uncertainty with unconditional random moves and the actor's prior."""
    acts = [a for a in d["actions"] if a["kind"] not in ("end_turn", "concede")]
    if not acts:
        return []
    # One position per card/target, sampled again at each visit.
    rng.shuffle(acts)
    options = {}
    for a in acts:
        if a["kind"] in ("play_card", "play_card_at"):
            key = (tuple(a["sources"]), a["target"])
        else:
            key = a["index"]
        options.setdefault(key, a)
    acts = list(options.values())
    faces = sketch.faces(d)
    x = torch.stack([sketch.action(faces, a) for a in acts])
    u = world.uncertainty(state, x)
    mixed = [rng.randrange(len(acts)), max(range(len(acts)), key=u.__getitem__)]
    if logits is None:
        rng.shuffle(mixed)
        mixed.extend(sorted(range(len(acts)), key=u.__getitem__, reverse=True))
    else:
        order = sorted(
            range(len(acts)),
            key=lambda i: float(logits[acts[i]["index"]]),
            reverse=True,
        )
        mixed = [order[0], *mixed, *order]
    return [(acts[i]["index"], x[i]) for i in list(dict.fromkeys(mixed))[:n]]


def laboratory(env, sketch, world, rng, cfg, opt, resume=None):
    """Interventions produce dynamics samples and revisitable starts only."""
    init = resume["seed"] if resume else seed(rng)
    match = resume["match"] if resume else cfg
    d = env.reset(seed=init, match_config=match)
    while d["observation"]["phase"] == "mulligan":
        d = env.step(0)["next"]
    seat = d["actor_seat"]
    pool = offer_groups(d, match["decks"][seat], rng)
    groups = [resume["offer"]] if resume else pool
    examples, starts = [], []
    refills = 0
    for group in groups:
        reserve = [card for hand in pool for card in hand]
        for card in group:
            reserve.remove(card)
        fork_seed = resume["fork_seed"] if resume else seed(rng)
        extra = resume["extra"] if resume else rng.randint(0, opt.mana)
        try:
            branch = env.experiment(fork_seed, group, extra)
        except RuntimeError as e:
            # Start-of-game effects may remove a requested copy.
            if "card absent from deck" in str(e) and not resume:
                continue
            raise
        prefix = []
        if resume:
            prefix = list(resume["prefix"])
            for step in prefix:
                if isinstance(step, int):
                    branch.step(step)
                else:
                    transfer, card = step
                    reserve.remove(card)
                    branch = branch.experiment(transfer, [card])
            if digest(branch.decision) != resume["hash"]:
                raise ValueError("lab archive replay mismatch")
        history = ()
        state = sketch.state(branch.decision)
        for _ in range(opt.depth):
            # Empty slots can bring in any other card in the pool. This
            # intervention is on the replay tape, never a dynamics target.
            o = branch.decision["observation"]
            if (
                reserve
                and not o["pending_choice"]
                and len(o["self_player"]["hand"]) < 10
                and rng.random() < 0.45
            ):
                card = reserve.pop()
                transfer = seed(rng)
                try:
                    branch = branch.experiment(transfer, [card])
                except RuntimeError as exc:
                    if "card absent from deck" not in str(exc):
                        raise
                else:
                    refills += 1
                    prefix.append((transfer, card))
                    history = ()
                    state = sketch.state(branch.decision)
            choices = select_actions(branch.decision, state, sketch, world, rng, 1)
            if not choices:
                break
            index, action = choices[0]
            nd = branch.step(index)["next"]
            if not nd or nd["actor_seat"] != seat:
                break
            after = sketch.state(nd)
            examples.extend(transitions(history, state, action, after))
            history = (*history, (state, action))[-(HORIZON - 1) :]
            state = after
            prefix.append(index)
            if len(prefix) < opt.depth * 3 and len(nd["actions"]) > 2:
                starts.append(
                    (
                        after,
                        {
                            "seed": init,
                            "match": match,
                            "fork_seed": fork_seed,
                            "extra": extra,
                            "offer": group,
                            "prefix": list(prefix),
                            "hash": digest(nd),
                        },
                    )
                )
    return {
        "kind": "lab",
        "examples": pack_examples(examples),
        "starts": starts,
        "offered": sum(map(len, groups)),
        "refills": refills,
        "revisited": bool(resume),
    }


@dataclass
class Node:
    env: object
    state: torch.Tensor
    line: tuple = ()
    history: tuple = ()


def propose(env, actor, sketch, world, memory, rng, opt, deck):
    """Open-ended in-turn search. No handcrafted goal or threat descriptors."""
    seat = env.decision["actor_seat"]
    turn = env.decision["observation"]["turn"]
    beam = [Node(env, sketch.state(env.decision))]
    oracle = LookaheadPolicy(actor)
    logits, values = oracle._forward([(env.decision, deck)])
    samples = []
    best = None
    steps = 0
    for _ in range(opt.depth):
        children = []
        for parent, row in zip(beam, logits, strict=True):
            d = parent.env.decision
            choices = select_actions(
                d, parent.state, sketch, world, rng, opt.branches, row
            )
            common_seed = seed(rng)
            for idx, action in choices:
                if steps >= opt.budget:
                    break
                branch = parent.env.fork(common_seed)
                tr = branch.step(idx)
                steps += 1
                line = (*parent.line, (digest(d), idx))
                nd = tr["next"]
                if nd is None:
                    if tr["rewards"][seat] == 1 and not tr["truncated"]:
                        return line, True, samples, steps
                    continue
                if nd["actor_seat"] != seat or nd["observation"]["turn"] != turn:
                    continue
                state = sketch.state(nd)
                samples.extend(transitions(parent.history, parent.state, action, state))
                history = (*parent.history, (parent.state, action))[-(HORIZON - 1) :]
                children.append(Node(branch, state, line, history))
        if not children:
            break
        logits, values = oracle._forward(
            [(node.env.decision, deck) for node in children]
        )
        top = int(values.argmax())
        if best is None or float(values[top]) > best[0]:
            best = (float(values[top]), children[top].line)
        if steps >= opt.budget:
            break
        # A slot for value, a random path and the rest for predicted diversity.
        z = world.embed(torch.stack([node.state for node in children]))
        far = diverse_indices(z, memory, opt.width, rng)
        keep = list(dict.fromkeys([top, far[0], rng.randrange(len(children)), *far]))[
            : opt.width
        ]
        beam = [children[i] for i in keep]
        logits = logits[keep]
    return (best[1] if best else ()), False, samples, steps


def normal_game(env, match, rng):
    """Generate a legal parent with no puzzle, hand, opponent or card annotations."""
    init = seed(rng)
    d = env.reset(seed=init, match_config=match)
    events = []
    turns = []
    while d:
        seat = d["actor_seat"]
        turn = d["observation"]["turn"]
        if d["observation"]["phase"] != "mulligan" and (
            not turns or turns[-1][1] != turn
        ):
            turns.append((seat, turn, len(events)))
        if rng.random() < 0.10:
            idx = rng.choice(
                [a["index"] for a in d["actions"] if a["kind"] != "concede"]
            )
        else:
            idx = env.heuristic_action(d["id"])
        events.append(idx)
        tr = env.step(idx)
        d = tr["next"]
    if tr["truncated"] or not turns:
        return None
    # Include unpromising prefixes and opposing seats, even with no prior win.
    draw = rng.random()
    loser = next((t for t in reversed(turns) if tr["rewards"][t[0]] < 0), None)
    if draw < 0.35:
        seat, turn, start = turns[-1]
    elif loser and draw < 0.70:
        seat, turn, start = loser
    else:
        seat, turn, start = rng.choice(turns[-6:])
    stop = next((j for _, _, j in turns if j > start), len(events))
    before = next((j for s, t, j in reversed(turns) if s == seat and t < turn), None)
    return {
        "match": match,
        "seed": init,
        "prefix": events[:start],
        "moves": events[start:stop],
        "previous": before,
        "won": tr["rewards"][seat] == 1 and stop == len(events),
    }


def play_out(env, seat, index, actor, match, limit=180):
    """Force exactly one move. Both branches then use the same policies to terminal."""
    turn = env.decision["observation"]["turn"]
    for _ in range(limit):
        d = env.decision
        tr = env.step(index)
        nd = tr["next"]
        if nd is None:
            if tr["truncated"]:
                return None
            return float(tr["rewards"][seat]), d["observation"]["turn"] == turn
        index = actor.choose(nd, match["decks"][nd["actor_seat"]])
    return None


def compare(env, actor, match, candidate, baseline, seeds):
    """Conservative paired terminal preference. No search scores enter labels."""
    if candidate == baseline:
        return None
    seat = env.decision["actor_seat"]
    outcomes = {candidate: [], baseline: []}
    immediate = {candidate: [], baseline: []}
    for done, s in enumerate(seeds, 1):
        for idx in (candidate, baseline):
            result = play_out(env.fork(s), seat, idx, actor, match)
            if result is None:
                return None
            reward, now = result
            outcomes[idx].append(reward)
            immediate[idx].append(reward == 1 and now)
        diffs = [x - y for x, y in zip(*outcomes.values())]
        if (
            min(diffs) < 0 < max(diffs)
            or sum(v != 0 for v in diffs) + len(seeds) - done < 2
        ):
            return None
    a, b = outcomes.values()
    # Discard ties, reversals and single lucky wins.
    if sum(a) == sum(b):
        return None
    better, worse = (candidate, baseline) if sum(a) > sum(b) else (baseline, candidate)
    return {
        "move": better,
        "baseline": worse,
        "outcomes": outcomes,
        "immediate": all(immediate[better]),
        "validation": seeds,
    }


def normal_task(env, actor, sketch, world, memory, rng, match, opt, recipe=None):
    """Work back from the end of a trajectory toward earlier legal decisions."""
    trace = recipe or normal_game(env, match, rng)
    result = {
        "kind": "normal",
        "examples": pack_examples([]),
        "steps": 0,
        "checks": 0,
        "revisited": bool(recipe),
        "proposal_win": False,
        "prior_turn": False,
    }
    if not trace:
        return result
    match = trace["match"]
    seat = replay(env, match, trace["seed"], trace["prefix"])["actor_seat"]
    deck = match["decks"][seat]
    actions = []
    if recipe:
        actions = trace["moves"]
    else:
        line, win, samples, steps = propose(
            env, actor, sketch, world, memory, rng, opt, deck
        )
        result.update(examples=pack_examples(samples), steps=steps, proposal_win=win)
        # A proposal may use a different draw or Secret. Stop at divergence.
        if win or not trace["won"]:
            for expected, idx in line:
                if not env.decision or digest(env.decision) != expected:
                    break
                actions.append(idx)
                env.step(idx)
        if not actions:
            actions = trace["moves"]
    # Each handoff is replayed in the original game, never in a lab fork.
    full = trace["prefix"] + actions
    start = len(trace["prefix"])
    if recipe:
        start = trace["floor"]
    d = replay(env, match, trace["seed"], full[:start])
    pivots = []
    for j in range(start, len(full)):
        if d["actor_seat"] == seat and len(d["actions"]) > 2:
            pivots.append(j)
        d = env.step(full[j])["next"]
        if not d:
            break
    for j in reversed(pivots):
        d = replay(env, match, trace["seed"], full[:j])
        greedy = actor.choose(d, deck)
        candidate = full[j]
        if candidate == greedy:
            # A successful trajectory that the student already plays is not
            # evidence of its optimality. Probe another available action.
            alternatives = select_actions(
                d, sketch.state(d), sketch, world, rng, opt.branches
            )
            candidate = next((idx for idx, _ in alternatives if idx != greedy), None)
            if candidate is None:
                continue
        result["checks"] += 1
        validation = compare(
            env,
            actor,
            match,
            candidate,
            greedy,
            [seed(rng) for _ in range(opt.samples)],
        )
        if validation:
            floor = start if recipe else trace.get("previous")
            if floor is None:
                floor = start
            anchor = trace.get("anchor", len(trace["prefix"]))
            back = j < anchor
            # Success is tested anew before moving farther back, including
            # the preceding turn. No future opponent action is ever forced.
            result["label"] = dict(
                match=match,
                seed=trace["seed"],
                prefix=full[:j],
                hash=digest(d),
                greedy=greedy,
                decision=d,
                prior_turn=back,
                **validation,
            )
            if j > floor:
                result["rewind"] = {
                    "match": match,
                    "seed": trace["seed"],
                    "prefix": full[:floor],
                    "moves": full[floor:j],
                    "floor": floor,
                    "anchor": anchor,
                }
            break
        if result["checks"] >= opt.checks:
            break
    return result


_CACHE = None
_SKETCH = None


def work(job):
    # Use the collector's existing pipe. Direct torch tensor transfer would
    # require a second per-process socket and a descriptor per tiny vector.
    row = _collect(job)
    if "examples" in row:
        row["examples"] = row["examples"].numpy()
    if "starts" in row:
        row["starts"] = [(x.numpy(), rec) for x, rec in row["starts"]]
    return row


def unpack(row):
    if "examples" in row:
        row["examples"] = torch.from_numpy(row["examples"])
    if "starts" in row:
        row["starts"] = [(torch.from_numpy(x), rec) for x, rec in row["starts"]]
    return row


@torch.no_grad()
def _collect(job):
    global _CACHE, _SKETCH
    folder, iteration, number, random_seed, kind, cfg, recipe, opt = job
    env = rollout._WORKER_ENV
    if _SKETCH is None:
        _SKETCH = Sketch(rollout._WORKER_CATALOG)
    key = (folder, iteration)
    if _CACHE is None or _CACHE[0] != key:
        saved = torch.load(
            Path(folder) / "sampling.pt", map_location="cpu", weights_only=False
        )
        if saved["iteration"] != iteration:
            raise ValueError("stale sampler")
        world = Dynamics()
        world.load_state_dict(saved["world"])
        world.eval()
        memory = world.embed(saved["archive"]) if len(saved["archive"]) else None
        _CACHE = key, world, memory
    _, world, memory = _CACHE
    rng = random.Random(random_seed)
    try:
        if kind == "lab":
            return laboratory(env, _SKETCH, world, rng, cfg, opt, recipe)
        actor = rollout._policy(
            {"kind": "model", "checkpoint": str(Path(folder) / "actor.pt")}, random_seed
        )
        return normal_task(env, actor, _SKETCH, world, memory, rng, cfg, opt, recipe)
    except RuntimeError as exc:
        # Bad Lua scripts or runaway trigger chains are never training data.
        if not any(
            token in str(exc)
            for token in (
                "script error:",
                "effect resolution exceeded",
                "card absent from deck",
            )
        ):
            raise
        return {"kind": kind, "error": str(exc), "number": number, "seed": random_seed}
