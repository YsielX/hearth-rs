"""Offline two-turn decision diagnostics. No fixture or label goes to training.

Run from the repository root with PYTHONPATH=python. Construct legal Mage
positions in which the same Ice Lance can either be saved for Frostbolt or
used to prevent lethal. Only a single mechanism is tested by this pilot.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from itertools import product
from pathlib import Path
from random import Random

import torch
from hearth_env import HearthEnv
from hearth_env.training.catalog import CardCatalog
from hearth_env.training.checkpoint import load_checkpoint
from hearth_env.training.policies import ModelPolicy
from hearth_env.training.tensorize import Tensorizer

RAPTOR, BALL, BOLT, LANCE = "CS2_172", "CS2_029", "CS2_024", "CS2_031"
POWER, COIN = "HERO_08bp", "GAME_005"
THREATS = ("CS2_200", "CFM_665", "GVG_071", "AT_101")
# All other draws cost at least nine, with no discounts or start effects.
# Neither player has more than eight mana at any point in the test.
INERT = [
    "AT_103",
    "AT_125",
    "BRM_027",
    "BRM_030",
    "CFM_670",
    "EX1_279",
    "EX1_560",
    "EX1_561",
    "EX1_562",
    "EX1_563",
    "EX1_572",
    "GVG_116",
    "ICC_833",
    "LOE_092",
    "LOOT_521",
    "LOOT_535",
    "LOOT_540",
    "NEW1_030",
    "OG_042",
    "OG_133",
    "OG_134",
    "OG_141",
    "OG_173",
    "OG_317",
    "OG_340",
    "UNG_071",
    "UNG_806",
]
PROBE = INERT + [RAPTOR, BOLT, BALL]


def config(decks):
    return {
        "classes": ["mage", "mage"],
        "hero_powers": [POWER, POWER],
        "decks": decks,
        "unrestricted": False,
    }


def faces(d):
    return {e["entity"]: e["card_id"] for e in d["observation"]["entities"]}


def arrange(env, seed, threat):
    """Invert the opening shuffle by dealing a deck of distinct cards."""
    d = env.reset(seed=seed, match_config=config([PROBE, PROBE]))
    hands = {}
    for _ in range(4):
        o = d["observation"]
        f = faces(d)
        hands[d["actor_seat"]] = [
            f[i] for i in o["self_player"]["hand"] if f[i] != COIN
        ]
        a = next(a for a in d["actions"] if a["kind"] in ("mulligan", "end_turn"))
        d = env.step(a["index"])["next"]
    hands[0] = [faces(d)[i] for i in d["observation"]["self_player"]["hand"]]
    rng = Random(seed)
    decks = []
    for side, early in enumerate(
        ([RAPTOR, BALL, BALL, BOLT, LANCE], [RAPTOR, BALL, BALL, threat])
    ):
        rng.shuffle(early)
        deck = [None] * 30
        for c, slot in zip(early, hands[side]):
            deck[PROBE.index(slot)] = c
        fillers = iter(rng.sample(INERT, 30 - len(early)))
        decks.append([c or next(fillers) for c in deck])
    return config(decks)


def setup(env, seed, match, danger, low):
    """Vary only whether each Raptor attacked once more before trading."""
    env.reset(seed=seed, match_config=match)
    prefix = []

    def play(kind, card=None, target=None):
        d = env.decision
        o, ids = d["observation"], faces(d)
        t = o["opponent"]["hero"] if target == "face" else target
        act = next(
            a
            for a in d["actions"]
            if a["kind"] == kind
            and (card is None or ids[a["sources"][0]] == card)
            and a.get("target") == t
        )
        prefix.append(act["index"])
        if env.step(act["index"])["next"] is None:
            raise ValueError("premature terminal")

    play("mulligan")
    play("mulligan")
    for turn in range(1, 7):
        if turn == 2:
            play("play_card", RAPTOR)
        if turn >= 4 or (turn == 3 and low):
            play("attack", RAPTOR, "face")
        if turn == 3 or (turn == 5 and (seed - 1) & 4):
            play("use_hero_power", POWER, "face")
        if turn == 4:
            play("play_card", BALL, "face")
        play("end_turn")
        if turn == 1:
            play("play_card", COIN)
            play("play_card", RAPTOR)
        if turn >= 4 or (turn == 3 and danger):
            play("attack", RAPTOR, "face")
        if turn == 2 and (seed - 1) & 8:
            play("use_hero_power", POWER, "face")
        if turn in (4, 5):
            play("play_card", BALL, "face")
        if turn == 6:
            play("play_card", THREATS[(seed - 1) % len(THREATS)])
        play("end_turn")
    o = env.decision["observation"]
    trade = next(i for i in o["opponent"]["board"] if faces(env.decision)[i] == RAPTOR)
    play("attack", RAPTOR, trade)
    play("play_card", BALL, "face")
    play("use_hero_power", POWER, "face")
    return prefix


def actions(d):
    o = d["observation"]
    ids = faces(d)
    result = {}
    for a in d["actions"]:
        kind = a["kind"]
        if kind == "concede":
            continue
        if kind == "end_turn":
            result["keep"] = a["index"]
        else:
            if kind != "play_card" or ids[a["sources"][0]] != LANCE:
                raise ValueError(f"unexpected alternative at root: {a}")
            target = a["target"]
            name = (
                "self"
                if target == o["self_player"]["hero"]
                else "face"
                if target == o["opponent"]["hero"]
                else "freeze"
            )
            result[name] = a["index"]
    if set(result) != {"keep", "freeze", "self", "face"}:
        raise ValueError("missing root alternatives")
    return result


def health(d):
    o = d["observation"]
    e = {x["entity"]: x for x in o["entities"]}
    return [
        e[o[s]["hero"]]["max_health"] - e[o[s]["hero"]]["damage"]
        for s in ("self_player", "opponent")
    ]


def guaranteed(root, seed, move):
    """Bounded minimax for this deterministic card subset, with short circuit.

    Every branch replays from the SAME hidden deal. Never redeterminize at
    opponent nodes, which would replace the known combo cards in our hand.
    """
    deadline = root.decision["observation"]["turn"] + 2

    def visit(path):
        env = root.fork(seed)
        for a in path:
            tr = env.step(a)
            if tr["truncated"]:
                raise ValueError("cutoff is not a label")
            if tr["next"] is None:
                return tr["rewards"][0] == 1
        d = env.decision
        o = d["observation"]
        if o["turn"] > deadline:
            return False
        if len(path) > 12:
            raise ValueError("unexpected long branch")
        mine = d["actor_seat"] == 0
        ids = faces(d)
        choices = []
        for a in d["actions"]:
            k = a["kind"]
            if k == "concede":
                continue
            if k == "play_card":
                if not mine or ids[a["sources"][0]] not in (LANCE, BOLT):
                    raise ValueError("uncontrolled draw")
            elif k not in ("end_turn", "attack", "use_hero_power"):
                raise ValueError("unexpected action kind")
            if not (o["turn"] == deadline and k == "end_turn"):
                choices.append(a)
        # Move ordering only. A win needs one own continuation and must
        # withstand every opponent reply. Unsuccessful paths can stop early.
        choices.sort(
            key=lambda a: (
                a["target"] != o["opponent"]["hero"],
                a["kind"] != "attack",
                not a["sources"] or ids[a["sources"][0]] != BOLT,
            )
        )
        return (any if mine else all)(visit(path + [a["index"]]) for a in choices)

    return visit([move])


def generate(env, seed):
    threat = THREATS[(seed - 1) % len(THREATS)]
    match = arrange(env, seed, threat)
    rows = []
    initial = None
    for danger, low in product((False, True), repeat=2):
        prefix = setup(env, seed, match, danger, low)
        obs = env.decision["observation"]
        ids = faces(env.decision)
        hand = [ids[i] for i in obs["self_player"]["hand"]]
        board = [ids[i] for i in obs["opponent"]["board"]]
        if initial is None:
            initial = hand
        if (
            hand != initial
            or board != [threat]
            or obs["self_player"]["board"]
            or obs["self_player"]["mana"] != 1
            or obs["turn"] != 13
            or not {LANCE, BOLT}.issubset(hand)
        ):
            raise ValueError("inconsistent pair")
        choices = actions(env.decision)
        winning = [k for k, i in choices.items() if guaranteed(env, seed, i)]
        label = {
            (False, False): "keep",
            (True, True): "freeze",
            (False, True): "either",
            (True, False): "neither",
        }[danger, low]
        # Fail if the engine does not reproduce the intended distinction.
        if (
            (label in ("keep", "freeze") and winning != [label])
            or (label == "either" and not {"keep", "freeze"}.issubset(winning))
            or (label == "neither" and winning)
        ):
            raise ValueError((seed, label, winning))
        rows.append(
            {
                "label": label,
                "hp": health(env.decision),
                "winning": winning,
                "prefix": prefix,
            }
        )
    return {"seed": seed, "threat": threat, "match": match, "rows": rows}


def make_group(seed):
    return generate(HearthEnv("data", config([PROBE, PROBE])), seed)


def finish(root, seed, deck, model, move):
    """Force only a correct first choice, then let the model finish unaided.

    The opponent attacks face before using its hero power on face. Only
    first-choice labels use minimax. Completion uses this fixed defense.
    """
    env = root.fork(seed)
    deadline = env.decision["observation"]["turn"] + 2
    for _ in range(12):
        tr = env.step(move)
        if tr["truncated"]:
            raise ValueError("truncated evaluation")
        d = tr["next"]
        if d is None:
            return tr["rewards"][0] == 1
        if d["observation"]["turn"] > deadline:
            return False
        if d["actor_seat"] == 0:
            move = model.choose(d, deck)
        else:
            face = d["observation"]["opponent"]["hero"]
            move = next(
                a["index"]
                for k in ("attack", "use_hero_power", "end_turn")
                for a in d["actions"]
                if a["kind"] == k and (k == "end_turn" or a["target"] == face)
            )
    raise ValueError("unresolved branch")


def score(env, catalog, checkpoint, groups, audit=False):
    model, state = load_checkpoint(checkpoint, catalog, strict_pack=True)
    policy = ModelPolicy(model.eval(), Tensorizer(catalog, model.config), device="cpu")
    records = []
    for group in groups:
        seed, match = group["seed"], group["match"]
        deck = match["decks"][0]
        for row in group["rows"]:
            env.reset(seed=seed, match_config=match)
            for move in row["prefix"]:
                env.step(move)
            d = env.decision
            if health(d) != row["hp"]:
                raise ValueError("prefix no longer matches")
            choices = actions(d)
            move = policy.choose(d, deck)
            choice = next(k for k, v in choices.items() if v == move)
            result = {"seed": seed, "label": row["label"], "choice": choice}
            if len(row["winning"]) == 1:
                if audit:
                    result["teacher"], result["extended"] = teacher_label(
                        env, group, policy, choices
                    )
                correct = row["winning"][0]
                result["correct"] = choice == correct
                result["after_first"] = finish(
                    env, seed, deck, policy, choices[correct]
                )
            records.append(result)
    stats = {}
    for label in ("keep", "freeze"):
        rows = [r for r in records if r["label"] == label]
        stats[label] = {
            "total": len(rows),
            "first": sum(r["correct"] for r in rows),
            "after_first": sum(r["after_first"] for r in rows),
            "both": sum(r["correct"] and r["after_first"] for r in rows),
            "actions": dict(Counter(r["choice"] for r in rows)),
        }
        if audit:
            stats[label]["teacher"] = dict(Counter(r["teacher"] for r in rows))
            stats[label]["extended"] = dict(Counter(r["extended"] for r in rows))
    stats["paired"] = sum(
        all(r["correct"] for r in records if r["seed"] == g["seed"] and "correct" in r)
        for g in groups
    )
    return {
        "checkpoint": str(checkpoint),
        "iteration": state["step"],
        "sha256": hashlib.sha256(checkpoint.read_bytes()).hexdigest(),
        "stats": stats,
        "records": records,
    }


@torch.no_grad()
def extend(root, group, policy, choices, seeds):
    """Test all root moves using the same hidden samples as the teacher.

    After this root the only decision left this turn is to pass. Both seats
    use the greedy model up through the next own turn. Report a move only if
    it is the unique one winning by then in every sampled continuation.
    """
    from hearth_env.training.lookahead import LookaheadPolicy

    deadline = root.decision["observation"]["turn"] + 2
    actor = LookaheadPolicy(policy)
    decks = group["match"]["decks"]
    won = Counter()
    active = [(k, root.fork(s), v) for k, v in choices.items() for s in seeds]
    for _ in range(12):
        pending = []
        for k, env, move in active:
            tr = env.step(move)
            if tr["truncated"]:
                raise ValueError("incomplete extension")
            d = tr["next"]
            if d is None:
                won[k] += int(tr["rewards"][0] == 1)
            elif d["observation"]["turn"] <= deadline:
                pending.append((k, env, d))
        if not pending:
            moves = [k for k in choices if won[k] == len(seeds)]
            return moves[0] if len(moves) == 1 else "no_label"
        logits, _ = actor._forward([(d, decks[d["actor_seat"]]) for _, _, d in pending])
        active = [
            (k, env, int(row.argmax()))
            for (k, env, _), row in zip(pending, logits, strict=True)
        ]
    raise ValueError("unresolved extension")


@torch.no_grad()
def teacher_label(env, group, policy, choices):
    from hearth_env.training.turn_expert import Budget, improve

    result = improve(
        env, policy, group["match"], Random(20261214 + group["seed"]), Budget()
    )
    if result is None:
        return "skipped", "skipped"
    if {p[0] for p in result["plans"] if p} != set(choices.values()):
        raise ValueError("different first-move candidates")
    extended = extend(env, group, policy, choices, result["seeds"])
    if not result["steps"]:
        return "no_label", extended
    first = result["steps"][0]["action"]
    return next(k for k, i in choices.items() if i == first), extended


def evaluate_checkpoint(job):
    checkpoint, groups, audit = job
    torch.set_num_threads(1)
    env = HearthEnv("data", config([PROBE, PROBE]))
    catalog = CardCatalog.build(env.card_catalog, env.pack_hash)
    before = hashlib.sha256(checkpoint.read_bytes()).hexdigest()
    result = score(env, catalog, checkpoint, groups, audit)
    if before != result["sha256"]:
        raise ValueError("checkpoint changed during evaluation")
    return result


def main():
    from concurrent.futures import ProcessPoolExecutor
    from multiprocessing import get_context

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--checkpoints", nargs="+", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--audit-expert", action="store_true")
    args = p.parse_args()
    if args.workers < 1:
        p.error("expected at least one worker")
    env = HearthEnv("data", config([PROBE, PROBE]))
    with ProcessPoolExecutor(args.workers, mp_context=get_context("spawn")) as pool:
        groups = list(pool.map(make_group, range(1, 17)))
        jobs = [(c, groups, args.audit_expert) for c in args.checkpoints]
        results = list(pool.map(evaluate_checkpoint, jobs))
    report = {
        "engine": env.engine_build,
        "pack": env.pack_hash,
        "groups": groups,
        "results": results,
    }
    for r in results:
        print(r["iteration"], json.dumps(r["stats"]))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
