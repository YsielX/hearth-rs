"""Offline experiment on complete verified prefixes from an ExIt run.

Read only frozen checkpoint and checksummed traces. Scoring includes all
corrected steps and free play with no prescribed continuation. No training
service or scheduler state is read or modified.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import multiprocessing as mp
import pickle
import random
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from statistics import mean

import torch
from exit_heads import load_actor
from hearth_env import HearthEnv
from hearth_env.training.catalog import CardCatalog
from hearth_env.training.checkpoint import load_checkpoint, save_checkpoint
from hearth_env.training.combo_curriculum import digest, replay
from hearth_env.training.config import ModelConfig
from hearth_env.training.distribution import policy_logits
from hearth_env.training.lookahead import LookaheadPolicy
from hearth_env.training.policies import ModelPolicy
from hearth_env.training.tensorize import Tensorizer, collate
from hearth_env.training.turn_learning import extract, learn, make_optimizer

SEED = 2026121407
SPLITS = {"train": (1, 100), "dev": (101, 120), "test": (121, 150)}
# scale of old weights, anchor strength, pool, passes
ARMS = {
    "standard": (1, True, "small", 4),
    "fast": (10, True, "small", 4),
    "free": (10, False, "small", 4),
    "broad": (10, True, "broad", 1),
    "wins": (10, True, "wins", 4),
    "guard": (10, True, "guard", 4),
}
# Diagnostic only. Keep it outside the dev ranking and the main trial.
PROBES = {"probe": (10, False, "probe", 64), "wide": (10, False, "wide", 16)}


def persist(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=2, allow_nan=False) + "\n")
    tmp.replace(path)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read(path):
    return json.loads(path.read_text())


def labels(run, i):
    return run / "labels" / f"{i:06d}.jsonl.gz"


def games(run, i):
    with gzip.open(labels(run, i), "rt") as f:
        return list(map(json.loads, f))


def init(run, output):
    global ENV, CAT, TENSOR, RUN, OUT
    RUN, OUT = run, output
    torch.set_num_threads(1)
    ENV = HearthEnv("data", games(run, 1)[0]["match"], history_limit=None)
    CAT = CardCatalog.build(ENV.card_catalog, ENV.pack_hash)
    payload = torch.load(RUN / "initial.pt", map_location="cpu", weights_only=False)
    if (
        payload["engine_build"] != ENV.engine_build
        or payload["catalog"]["pack_hash"] != ENV.pack_hash
    ):
        raise ValueError("replay build mismatch")
    TENSOR = Tensorizer(CAT, ModelConfig.from_dict(payload["model_config"]))


def eligible(r):
    return r["immediate"] or any(s["action"] != s["greedy"] for s in r["steps"])


def cache_path(out, i):
    return out / "cache" / f"{i:06d}.pkl"


def prepare_one(job):
    i, expected = job
    if sha(labels(RUN, i)) != expected:
        raise ValueError("source labels changed")
    records = []
    for j, g in enumerate(games(RUN, i)):
        at = {r["at"]: (k, r) for k, r in enumerate(g["roots"]) if eligible(r)}
        if not at:
            continue
        d = ENV.reset(seed=g["seed"], match_config=g["match"])
        for p in range(max(at) + 1):
            if p in at:
                k, r = at[p]
                if digest(d) != r["steps"][0]["hash"]:
                    raise ValueError("different root")
                b = ENV.fork(r["seeds"][0])
                greedy = []
                for s in r["steps"]:
                    x = b.decision
                    if digest(x) != s["hash"] or x["actor_seat"] != r["seat"]:
                        raise ValueError("different prefix")
                    s["packed"] = TENSOR.pack(
                        TENSOR.encode(x, g["match"]["decks"][r["seat"]])
                    )
                    greedy.append(s["greedy"])
                    b.step(s["action"])
                rec = extract(g, r)
                rec.update(key=(i, j, k), greedy=greedy, mode=g["mode"], seed=g["seed"])
                records.append(rec)
            if p < max(at):
                d = ENV.step(g["history"][p])["next"]
    path = cache_path(OUT, i)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(pickle.dumps(records, protocol=5))
    tmp.replace(path)
    return i, len(records), sha(path)


def prepare(args):
    run, out = args.run, args.out
    (out / "cache").mkdir(parents=True, exist_ok=True)
    initial = sha(run / "initial.pt")
    if read(run / "manifest.json")["initial_sha"] != initial:
        raise ValueError("anchor changed")
    ranges = range(1, SPLITS["test"][1] + 1)
    source = {i: sha(labels(run, i)) for i in ranges}
    manifest = {
        "anchor": initial,
        "labels": source,
        "splits": SPLITS,
        "seed": SEED,
        "cache": {},
    }
    with ProcessPoolExecutor(
        args.workers,
        mp_context=mp.get_context("fork"),
        initializer=init,
        initargs=(run, out),
    ) as pool:
        for i, n, h in pool.map(prepare_one, source.items()):
            manifest["cache"][i] = h
            if i % 10 == 0:
                print("ready", i, n, flush=True)
    persist(out / "data.json", manifest)


def records(out, split):
    manifest = read(out / "data.json")
    rows = []
    a, b = SPLITS[split]
    for i in range(a, b + 1):
        data = cache_path(out, i).read_bytes()
        if hashlib.sha256(data).hexdigest() != manifest["cache"][str(i)]:
            raise ValueError("cache mismatch")
        rows.extend(pickle.loads(data))
    return rows


def cli():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "operation", choices=["prepare", "train", "score", "finish", "select", "probe"]
    )
    p.add_argument("--run", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--split", choices=list(SPLITS), default="dev")
    p.add_argument("--arms", nargs="+", default=list(ARMS))
    return p.parse_args()


def pools(rows):
    """Match trajectory lengths and win status exactly at each broad draw."""
    rng = random.Random(SEED)
    groups = defaultdict(list)
    for r in rows:
        if r["changed"]:
            groups[(r["win"], len(r["moves"]))].append(r)
    blocks = []
    for group in groups.values():
        rng.shuffle(group)
        blocks.extend(group[i : i + 4] for i in range(0, len(group) - 3, 4))
    blocks = rng.sample(blocks, 512)
    broad = [[block[i] for block in blocks] for i in range(4)]
    wins = [r for r in rows if r["win"] and r["changed"]]
    others = [r for r in rows if not r["win"] and r["changed"]]
    guards = [r for r in rows if r["win"] and not r["changed"]]
    more = 512 - len(wins)
    if not 0 < more < 512:
        raise ValueError("unexpected win count for this study")
    result = {
        "small": [broad[0]],
        "broad": broad,
        "wins": [wins + rng.sample(others, more)],
        "guard": [wins + rng.sample(guards, more)],
    }
    by_game = {r["seed"]: r for r in wins}
    result["probe"] = [rng.sample(list(by_game.values()), 32)]
    used = {r["seed"] for r in result["probe"][0]}
    others = [r for seed, r in by_game.items() if seed not in used]
    result["wide"] = [result["probe"][0] + rng.sample(others, 96)]
    return result


def schedule(sources, repeat):
    rng = random.Random(SEED + 1)
    batches = []
    for group in sources * repeat:
        order = list(group)
        rng.shuffle(order)
        for pos in range(0, len(order), 16):
            batches.append(order[pos : pos + 16])
    return batches


def model_path(run, out, name):
    if name == "initial":
        return run / "initial.pt"
    if name == "production":
        return run / "snapshots/step-000100.pt"
    if (out / name / "heads.pt").is_file():
        return out / name / "heads.pt"
    return out / name / "model.pt"


def check_anchor():
    if read(OUT / "data.json")["anchor"] != sha(RUN / "initial.pt"):
        raise ValueError("different anchor")


def train_one(name):
    scale, anchored, pool, repeat = (ARMS | PROBES)[name]
    batches = schedule(pools(records(OUT, "train"))[pool], repeat)
    return fit(name, batches, scale, anchored, SEED)


def fit(name, batches, scale, anchored, seed):
    """Train one independent copy from the frozen checkpoint."""
    check_anchor()
    torch.set_num_threads(2)
    torch.manual_seed(seed)
    folder = OUT / name
    folder.mkdir(parents=True, exist_ok=True)
    if (folder / "model.pt").exists():
        raise FileExistsError(folder / "model.pt")
    model, _ = load_checkpoint(RUN / "initial.pt", CAT, strict_pack=True)
    anchor, _ = load_checkpoint(RUN / "initial.pt", CAT, strict_pack=True)
    anchor.eval().requires_grad_(False)
    opt = make_optimizer(model)
    for group in opt.param_groups[:2]:
        group["lr"] *= scale
    keys = [[r["key"] for r in b] for b in batches]
    info = {
        "name": name,
        "seed": seed,
        "lr": [g["lr"] for g in opt.param_groups],
        "anchored": anchored,
        "unique": len({k for b in keys for k in b}),
        "steps": len(keys),
        "routes": sum(map(len, keys)),
        "targets": sum(len(r["moves"]) for b in batches for r in b),
        "immediate": sum(r["win"] for b in batches for r in b),
        "corrections": sum(r["win"] and r["changed"] for b in batches for r in b),
        "changed": sum(r["changed"] for b in batches for r in b),
        "batch_profile": [
            (sum(len(r["moves"]) for r in b), sum(r["win"] for r in b)) for b in batches
        ],
        "keys": keys,
    }
    if info["routes"] != 2048 or len(batches) != 128:
        raise ValueError("wrong optimization budget")
    persist(folder / "inputs.json", info)
    with (folder / "loss.jsonl").open("w") as f:
        for i, b in enumerate(batches, 1):
            # With an unanchored student the detached target is its own
            # deterministic distribution, i.e. no pull to the initial actor.
            losses = learn(model, anchor if anchored else model, opt, TENSOR, b)
            print(
                json.dumps(dict(step=i, **losses), allow_nan=False), file=f, flush=True
            )
            if i % 32 == 0:
                print(name, "updates", i, flush=True)
    save_checkpoint(
        folder / "model.pt", model, CAT, step=len(batches), phase="transfer_" + name
    )
    return name, sha(folder / "model.pt")


def frozen(name):
    path = model_path(RUN, OUT, name)
    return load_actor(path, CAT), sha(path)


def reduce_items(items):
    return {
        "n": len(items),
        "count": sum(r["correct"] for r in items),
        "rate": mean(r["correct"] for r in items),
        "prob": mean(r["prob"] for r in items),
        "nll": mean(r["nll"] for r in items),
    }


@torch.no_grad()
def score_one(job):
    split, name = job
    check_anchor()
    model, h = frozen(name)
    data = records(OUT, split)
    if split == "train":
        common = {
            tuple(k) for b in read(OUT / "standard/inputs.json")["keys"] for k in b
        }
        data = [r for r in data if tuple(r["key"]) in common]
    inp = []
    for record in data:
        for n, (a, g, buf) in enumerate(
            zip(record["moves"], record["greedy"], record["inputs"], strict=True)
        ):
            if a != g:
                inp.append(
                    (
                        buf,
                        {
                            "id": (*record["key"], n),
                            "target": a,
                            "previous": g,
                            "win": record["win"],
                        },
                    )
                )
    items = []
    for n in range(0, len(inp), 32):
        batch = inp[n : n + 32]
        b = collate([TENSOR.unpack(s) for s, _ in batch])
        logp = policy_logits(model.policy_value(b)[0], b).log_softmax(-1)
        for row, (_, item) in zip(logp, batch, strict=True):
            a = item["target"]
            move = int(row.argmax())
            item.update(
                choice=move,
                correct=move == a,
                prob=float(row[a].exp()),
                nll=-float(row[a]),
            )
            items.append(item)
    result = {
        "model": name,
        "sha": h,
        "all": reduce_items(items),
        "direct": reduce_items([r for r in items if r["win"]]),
        "items": items,
    }
    persist(OUT / "scores" / f"{name}-{split}.json", result)
    return name, split, result["all"]


def live_init(run, out, names):
    global POLICIES
    init(run, out)
    check_anchor()
    POLICIES = {
        name: LookaheadPolicy(ModelPolicy(frozen(name)[0], TENSOR, device="cpu"))
        for name in names
    }


@torch.no_grad()
def test_turn(job, *, branch_seeds=None, diagnostics=False):
    i, j, k = job
    g = games(RUN, i)[j]
    r = g["roots"][k]
    seeds = r["seeds"] if branch_seeds is None else branch_seeds
    if len(set(seeds)) != len(r["seeds"]) or len(seeds) != len(r["seeds"]):
        raise ValueError("unexpected number of distinct worlds")
    seat = r["seat"]
    deck = g["match"]["decks"][seat]
    d = replay(ENV, g["match"], g["seed"], g["history"][: r["at"]])
    if digest(d) != r["steps"][0]["hash"] or not r["immediate"]:
        raise ValueError("invalid evaluation position")
    differences = sum(s["action"] != s["greedy"] for s in r["steps"])
    row = {
        "key": job,
        "correction": differences > 0,
        "changed_actions": differences,
        "game_seed": g["seed"],
        "original": r["turn_wins"][0],
        "scores": {},
    }
    for name, pol in POLICIES.items():
        wins = [False] * len(seeds)
        active = [(n, ENV.fork(s)) for n, s in enumerate(seeds)]
        for step in range(128):
            if not active:
                break
            logits, _ = pol._forward([(branch.decision, deck) for _, branch in active])
            if diagnostics and step == 0:
                row.setdefault("first", {})[name] = int(logits[0].argmax())
                gate = getattr(pol.base.model.action_scorer, "last_gate", None)
                if gate is not None:
                    row.setdefault("gate", {})[name] = float(gate[0, 0])
            next_active = []
            for (n, branch), logit in zip(active, logits, strict=True):
                tr = branch.step(int(logit.argmax()))
                if tr["truncated"]:
                    raise ValueError("truncation")
                x = tr["next"]
                if x is None:
                    wins[n] = tr["rewards"][seat] == 1
                elif x["actor_seat"] == seat and x["observation"]["turn"] == r["turn"]:
                    next_active.append((n, branch))
            active = next_active
        if active:
            raise ValueError("unfinished turn")
        row["scores"][name] = wins
    return row


def finish(args):
    paths = {n: model_path(args.run, args.out, n) for n in args.arms}
    hashes = {n: sha(p) for n, p in paths.items()}
    probe = args.operation == "probe"
    tasks = [
        r["key"]
        for r in records(args.out, args.split)
        if r["win"] and (not probe or r["changed"])
    ]
    with ProcessPoolExecutor(
        args.workers,
        mp_context=mp.get_context("fork"),
        initializer=live_init,
        initargs=(args.run, args.out, args.arms),
    ) as pool:
        rows = []
        for r in pool.map(test_turn, tasks):
            rows.append(r)
            if len(rows) % 50 == 0:
                print("assessed", len(rows), "of", len(tasks), flush=True)
    if hashes != {n: sha(p) for n, p in paths.items()}:
        raise ValueError("changed checkpoint")
    stats = {}
    for name in args.arms:
        stats[name] = {
            key: sum(
                all(r["scores"][name])
                for r in rows
                if kind is None or r["correction"] == kind
            )
            for key, kind in [("all", None), ("hard", True), ("easy", False)]
        }
    panel = next((n for n in PROBES if n in args.arms), "finish")
    persist(
        args.out / ("probe.json" if probe else f"{panel}-{args.split}.json"),
        {"models": hashes, "stats": stats, "rows": rows},
    )
    print(stats)


def select(out):
    """Pick the dev winner without consulting games or test-set metrics."""
    turns = read(out / "finish-dev.json")
    ranking = {}
    for name in ARMS:
        scored = read(out / "scores" / f"{name}-dev.json")
        if scored["sha"] != turns["models"][name]:
            raise ValueError("dev models differ")
        ranking[name] = (turns["stats"][name]["all"], scored["all"]["count"])
    winner = max(ranking, key=ranking.get)
    result = {"winner": winner, "ranking": ranking, "arms": ARMS}
    dest = out / "selection.json"
    if dest.exists() and read(dest) != json.loads(json.dumps(result)):
        raise ValueError("dev selection changed")
    persist(dest, result)
    print(winner)


def execute(args):
    if args.operation == "probe":
        args.split = "train"
        args.arms = ["initial", "probe"]
        with ProcessPoolExecutor(
            1,
            mp_context=mp.get_context("fork"),
            initializer=init,
            initargs=(args.run, args.out),
        ) as pool:
            if not model_path(args.run, args.out, "probe").exists():
                print(pool.submit(train_one, "probe").result(), flush=True)
        finish(args)
        return
    if args.operation == "select":
        select(args.out)
        return
    if args.operation == "finish":
        finish(args)
        return
    if args.operation == "prepare":
        prepare(args)
        return
    with ProcessPoolExecutor(
        args.workers,
        mp_context=mp.get_context("fork"),
        initializer=init,
        initargs=(args.run, args.out),
    ) as pool:
        if args.operation == "score":
            for row in pool.map(score_one, [(args.split, n) for n in args.arms]):
                print(row, flush=True)
        if args.operation == "train":
            for name, h in pool.map(train_one, args.arms):
                print(name, h, flush=True)


if __name__ == "__main__":
    execute(cli())
