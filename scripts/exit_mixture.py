"""Paired mixture sweep on the frozen supervised routes of an ExIt run."""

from __future__ import annotations

import argparse
import multiprocessing as mp
import random
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from itertools import pairwise
from pathlib import Path

import exit_transfer as study

RATES = (0, 10, 25, 50, 100)
SEEDS = (2026121411, 2026121412, 2026121413)
OFFSETS = (30000000, 40000000, 50000000)
STEPS, BATCH = 128, 16
FIRST, LAST = 151, 188


def name(rep, rate):
    return f"r{rep}-p{rate:03d}"


def count(rate, steps=STEPS):
    return round(steps * BATCH * rate / 100)


def schedules(rows, seed):
    """Create nested mixtures. At each slot the two options have equal length."""
    rng = random.Random(seed)
    hard = []
    regular = defaultdict(list)
    for row in rows:
        if row["win"] and row["changed"]:
            hard.append(row)
        else:
            regular[len(row["moves"])].append(row)
    if len(hard) < BATCH or any(len(r["moves"]) not in regular for r in hard):
        raise ValueError("insufficient examples for length matching")
    # Assign positions for the smallest ratio first, so all nonzero rates
    # see the complete hard pool once before duplicating routes.
    columns = [rng.sample(range(BATCH), BATCH) for _ in range(STEPS)]
    layout = [[None] * BATCH for _ in range(STEPS)]
    unused = []
    seen = [set() for _ in range(STEPS)]
    for low, high in pairwise(RATES):
        for t in range(STEPS):
            a = count(low, t + 1) - count(low, t)
            b = count(high, t + 1) - count(high, t)
            for col in columns[t][a:b]:
                if not unused:
                    unused = rng.sample(hard, len(hard))
                # Prefer a different row when the remaining pass permits it.
                at = next(
                    (
                        i
                        for i in range(len(unused) - 1, -1, -1)
                        if unused[i]["key"] not in seen[t]
                    ),
                    -1,
                )
                picked = unused.pop(at)
                seen[t].add(picked["key"])
                layout[t][col] = (high, picked)
    decks = defaultdict(list)
    batches = {rate: [] for rate in RATES}
    for line in layout:
        ordinary = []
        for _, r in line:
            size = len(r["moves"])
            if not decks[size]:
                decks[size] = rng.sample(regular[size], len(regular[size]))
            ordinary.append(decks[size].pop())
        for rate in RATES:
            batches[rate].append(
                [
                    r if rate >= limit else other
                    for (limit, r), other in zip(line, ordinary, strict=True)
                ]
            )
    return batches


def prepare(args):
    run, out, source = args.run, args.out, args.source
    src = study.read(source / "data.json")
    if (
        src["anchor"] != study.sha(run / "initial.pt")
        or src["anchor"] != study.read(run / "manifest.json")["initial_sha"]
    ):
        raise ValueError("anchor changed")
    prior, new, tasks = set(), set(), []
    hashes = {}
    hard = 0
    for i in range(1, LAST + 1):
        hashes[i] = study.sha(study.labels(run, i))
        if i < FIRST and hashes[i] != src["labels"][str(i)]:
            raise ValueError("source labels changed")
        for j, g in enumerate(study.games(run, i)):
            if "seed" not in g:
                continue
            if i < FIRST:
                prior.add(g["seed"])
                continue
            new.add(g["seed"])
            for k, r in enumerate(g["roots"]):
                if r["immediate"]:
                    if len(set(r["seeds"])) != 3 or r["turn_wins"][r["best"]] != 3:
                        raise ValueError("unverified example")
                    tasks.append((i, j, k))
                    hard += any(s["greedy"] != s["action"] for s in r["steps"])
    if prior.intersection(new):
        raise ValueError("repeated deal across panels")
    rows = study.records(source, "train")
    if max(r["key"][0] for r in rows) > 100:
        raise ValueError("unexpected training rows")
    protocol = {
        "anchor": src["anchor"],
        "source": study.sha(source / "data.json"),
        "schedule": study.sha(run / "evaluation_matches.json"),
        "rates": RATES,
        "seeds": SEEDS,
        "offsets": OFFSETS,
        "steps": STEPS,
        "batch_size": BATCH,
        "lr_scale": 10,
        "anchor_kl": 0.25,
        "labels": hashes,
        "tasks": tasks,
        "test_games": len(new),
        "hard": hard,
        "train_routes": len(rows),
        "train_hard": sum(r["win"] and r["changed"] for r in rows),
    }
    if (out / "data.json").exists():
        raise FileExistsError("use a fresh study directory")
    study.persist(out / "data.json", protocol)
    print(len(new), "fresh games", len(tasks), "turns", hard, "corrections")


def train_one(job):
    rep, rate, source = job
    if study.sha(source / "data.json") != study.read(study.OUT / "data.json")["source"]:
        raise ValueError("source manifest changed")
    seed = SEEDS[rep]
    batches = schedules(study.records(source, "train"), seed)[rate]
    return study.fit(name(rep, rate), batches, 10, True, seed)


def train(args):
    jobs = [(rep, rate, args.source) for rep in range(len(SEEDS)) for rate in RATES]
    with ProcessPoolExecutor(
        args.workers,
        mp_context=mp.get_context("fork"),
        initializer=study.init,
        initargs=(args.run, args.out),
    ) as pool:
        for row in pool.map(train_one, jobs):
            print(*row, flush=True)


def fresh_turn(job):
    """Independently resample the hidden world without changing the public root."""
    i, j, k = job
    rng = random.Random(20261214 + 10000 * i + 100 * j + k)
    seeds = rng.sample(range(2**61, 2**62), 3)
    row = study.test_turn(job, branch_seeds=seeds)
    row["seeds"] = seeds
    return row


def choose(rows):
    """Select among mixtures only on old corrections. Use replicate zero for search."""
    counts = {
        pct: [
            sum(all(r["scores"][name(rep, pct)]) for r in rows)
            for rep in range(len(SEEDS))
        ]
        for pct in RATES
    }
    rate = max(RATES[1:-1], key=lambda p: sum(counts[p]))
    return {"name": name(0, rate), "rate": rate, "counts": counts}


def evaluate(args):
    meta = study.read(args.out / "data.json")
    selecting = args.command == "choose"
    tasks = []
    for i in range(101, FIRST) if selecting else range(FIRST, LAST + 1):
        if study.sha(study.labels(args.run, i)) != meta["labels"][str(i)]:
            raise ValueError("source labels changed")
        for j, g in enumerate(study.games(args.run, i)):
            for k, r in enumerate(g["roots"]):
                if r["immediate"] and any(
                    s["action"] != s["greedy"] for s in r["steps"]
                ):
                    tasks.append([i, j, k])
    if not selecting and len(tasks) != meta["hard"]:
        raise ValueError("unexpected test panel")
    names = ["initial"] + [name(rep, pct) for rep in range(len(SEEDS)) for pct in RATES]
    paths = {n: study.model_path(args.run, args.out, n) for n in names}
    hashes = {n: study.sha(path) for n, path in paths.items()}
    with ProcessPoolExecutor(
        args.workers,
        mp_context=mp.get_context("fork"),
        initializer=study.live_init,
        initargs=(args.run, args.out, names),
    ) as pool:
        if selecting:
            rows = list(pool.map(study.test_turn, tasks))
            result = {"models": hashes, "rows": rows, **choose(rows)}
            path = args.out / "selection.json"
        else:
            if study.read(args.out / "selection.json")["models"] != hashes:
                raise ValueError("models changed since selection")
            rows = []
            for row in pool.map(study.test_turn, meta["tasks"]):
                rows.append(row)
                if len(rows) % 100 == 0:
                    print("turns", len(rows), flush=True)
            if [r["key"] for r in rows if r["correction"]] != tasks:
                raise ValueError("unexpected correction keys")
            result = {
                "models": hashes,
                "rows": rows,
                "fresh": list(pool.map(fresh_turn, tasks)),
            }
            path = args.out / "turns.json"
    if hashes != {n: study.sha(path) for n, path in paths.items()}:
        raise ValueError("checkpoint changed during evaluation")
    study.persist(path, result)
    print(result["name"] if selecting else str(path))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=("prepare", "train", "choose", "turns"))
    p.add_argument("--run", type=Path, required=True)
    p.add_argument("--source", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--workers", type=int, default=12)
    args = p.parse_args()
    if args.command == "prepare":
        prepare(args)
    elif args.command == "train":
        train(args)
    else:
        evaluate(args)


if __name__ == "__main__":
    main()
