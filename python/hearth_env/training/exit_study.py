"""CPU Expert Iteration study on full legal turns with long-term public memory."""

from __future__ import annotations

import argparse
import fcntl
import gzip
import hashlib
import json
import random
import signal
import time
from collections import Counter
from dataclasses import asdict
from pathlib import Path

import torch

from hearth_env import HearthEnv

from . import tactics
from .adaptive import evaluate
from .catalog import CardCatalog
from .checkpoint import load_checkpoint, save_checkpoint
from .combo_curriculum import seed
from .combo_study import atomic_json
from .decks import Deck, match_config
from .manifests import archetype_labels, load_split_paths
from .rollout import ParallelCollector
from .study import scheduled_matches
from .tensorize import Tensorizer
from .turn_expert import Budget, collect
from .turn_learning import make_optimizer, update


def read(path):
    return json.loads(path.read_text())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def jobs(path, rng, n, decks, groups, focus, hard, budget):
    # Half broad class/archetype sampling, one quarter tagged decks, one
    # quarter revisiting decks where search corrected the student. New deal
    # and opponent each time. Only declared training indices are eligible.
    fixtures = scheduled_matches(decks, n, seed(rng), groups)
    tasks = []
    for i, m in enumerate(fixtures):
        mode = "general"
        seat = None
        if i % 4 == 1 and focus:
            mode = "focus"
            seat = rng.randrange(2)
            two = [rng.choice(decks), rng.choice(decks)]
            two[seat] = rng.choice(focus)
            m = match_config(*two)
        elif i % 4 == 3:
            mode = "reserve"
            if hard:
                seat = rng.randrange(2)
                two = [rng.choice(decks), rng.choice(decks)]
                two[seat] = decks[rng.choice(hard)]
                m = match_config(*two)
        tasks.append((str(path), seed(rng), m, mode, seat, budget))
    return tasks


def check_games(results, tasks, indices, hard):
    for game, task in zip(results, tasks, strict=True):
        if game["key"] != task[1]:
            raise ValueError("wrong sampling seed")
        if "error" in game:
            continue
        if game["match"] != task[2] or any(
            tuple(deck) not in indices for deck in game["match"]["decks"]
        ):
            raise ValueError("non-training match in ExIt")
        for root in game["roots"]:
            if len(root["steps"]) >= 2 and any(
                s["action"] != s["greedy"] for s in root["steps"]
            ):
                hard.append(indices[tuple(game["match"]["decks"][root["seat"]])])
    return hard[-512:]


def study(args, root):
    torch.set_num_threads(args.threads)
    rng = random.Random(args.seed)
    torch.manual_seed(args.seed)
    prior = args.prior
    split = prior / "splits/deck_split_manifest.json"
    train, val = (
        [Deck.from_file(p) for p in load_split_paths(split, part)]
        for part in ("train", "validation")
    )
    indices = {tuple(d.cards): i for i, d in enumerate(train)}
    if set(indices) & {tuple(d.cards) for d in val}:
        raise ValueError("overlapping splits")
    groups = archetype_labels(train)
    focus = [d for d in train if d.strategy == "combo"]
    evaluation = read(prior / "evaluation_matches.json")
    matches = {k: evaluation[k][: args.eval_groups] for k in ("seen", "unseen")}
    if not all(len(x) == args.eval_groups for x in matches.values()):
        raise ValueError("incomplete schedule")
    eval_seed = read(prior / "manifest.json")["arguments"]["seed"]
    fixtures = tactics.cases(tactics.FIXTURES / "combos.jsonl")
    env = HearthEnv(args.data, match_config(train[0], train[1]), history_limit=None)
    cat = CardCatalog.build(env.card_catalog, env.pack_hash)
    budget = Budget(**{k: getattr(args, k) for k in Budget.__dataclass_fields__})
    settings = {
        "format": 1,
        "engine": env.engine_build,
        "pack": env.pack_hash,
        "seed": args.seed,
        "eval_seed": eval_seed,
        "budget": asdict(budget),
        "games": args.games,
        "split_sha": sha(split),
        "schedule_sha": sha(prior / "evaluation_matches.json"),
        "eval_groups": args.eval_groups,
        "eval_every": args.eval_every,
        "puzzles_sha": sha(tactics.FIXTURES / "combos.jsonl"),
    }
    latest = root / "latest.pt"
    manifest = root / "manifest.json"
    initial = root / "initial.pt"
    if args.resume:
        original = read(manifest)
        if original["settings"] != settings or sha(initial) != original["initial_sha"]:
            raise ValueError("different study settings, data or anchor")
        if args.initial:
            raise ValueError("omit --initial on resume")
        student, saved = load_checkpoint(latest, cat, strict_pack=True)
        state = saved["experiment"]
    else:
        if manifest.exists() or latest.exists() or initial.exists():
            raise ValueError("fresh study requires a new directory")
        if not args.initial:
            raise ValueError("missing --initial")
        student, payload = load_checkpoint(args.initial, cat, strict_pack=True)
        student.enable_sequence_head()
        student.enable_turn_memory(budget.horizon)
        upgraded = student.state_dict()
        if not all(torch.equal(upgraded[k], v) for k, v in payload["model"].items()):
            raise ValueError("changed a pretrained tensor during upgrade")
        save_checkpoint(initial, student, cat, phase="exit_initial")
        state = {"iteration": 0, "hard": [], "replay": [], "wins": [], "totals": {}}
        atomic_json(root / "evaluation_matches.json", matches)
        atomic_json(
            manifest,
            {
                "settings": settings,
                "arguments": {"data": args.data, "seed": eval_seed},
                "train": len(train),
                "focus": len(focus),
                "validation": len(val),
                "started": time.time(),
                "source": str(args.initial.resolve()),
                "source_sha": sha(args.initial),
                "source_tensors": len(payload["model"]),
                "initial_sha": sha(initial),
                "parameters": sum(p.numel() for p in student.parameters()),
                "workers": args.workers,
                "minutes": args.minutes,
            },
        )
    anchor, _ = load_checkpoint(initial, cat, strict_pack=True)
    anchor.eval().requires_grad_(False)
    student.eval()
    optimizer = make_optimizer(student)
    tensorizer = Tensorizer(cat, student.config)
    if args.resume:
        optimizer.load_state_dict(saved["optimizer"])
        rng.setstate(state["random"])
        torch.set_rng_state(state["torch_rng"])
    for folder in ("metrics", "labels", "snapshots"):
        (root / folder).mkdir(exist_ok=True)
    stop = False

    def halt(*_):
        nonlocal stop
        stop = True

    def stopping():
        return stop or (root / "STOP").exists()

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, halt)

    def checkpoint():
        state.update(random=rng.getstate(), torch_rng=torch.get_rng_state())
        save_checkpoint(
            latest,
            student,
            cat,
            optimizer=optimizer,
            step=state["iteration"],
            phase="exit",
            extra_state={"experiment": state},
        )

    def assess(pool):
        i = state["iteration"]
        snap = root / "snapshots" / f"step-{i:06d}.pt"
        save_checkpoint(snap, student, cat, step=i, phase="exit_actor")
        combo = tactics.plain_score(pool, snap, fixtures)
        evaluations = {}
        for j, (name, panel) in enumerate(matches.items()):
            row = evaluate(pool, env, snap, panel, eval_seed + 10**12 + j * 10**6)
            if not row["valid"]:
                raise ValueError("incomplete evaluation")
            evaluations[name] = row
        result = {"iteration": i, "combo": combo, "evaluations": evaluations}
        atomic_json(root / f"evaluation-{i:06d}.json", result)
        print(
            json.dumps(
                {
                    "event": "evaluation",
                    "iteration": i,
                    "combo": combo,
                    "score": sum(x["score"] for x in evaluations.values()) / 2,
                }
            ),
            flush=True,
        )

    start = time.monotonic()
    if not args.resume:
        checkpoint()
    atomic_json(
        root / "status.json",
        {
            "reason": "running",
            "started": time.time(),
            "from_iteration": state["iteration"],
        },
    )
    with ParallelCollector(
        args.data, env.match_config, workers=args.workers, history_limit=None
    ) as pool:
        n = state["iteration"]
        if (
            not stopping()
            and not (root / f"evaluation-{n:06d}.json").exists()
            and n % args.eval_every == 0
        ):
            assess(pool)
        while (
            state["iteration"] < args.iterations
            and not stopping()
            and time.monotonic() - start < args.minutes * 60
        ):
            then = time.monotonic()
            i = state["iteration"] + 1
            path = root / "actor.pt"
            save_checkpoint(path, student, cat, step=i - 1, phase="exit_actor")
            tasks = jobs(
                path, rng, args.games, train, groups, focus, state["hard"], budget
            )
            results = list(pool.executor.map(collect, tasks))
            errors = [r for r in results if "error" in r]
            if len(errors) > max(1, args.games // 10):
                raise RuntimeError(str(errors[:2]))
            state["hard"] = check_games(results, tasks, indices, state["hard"])
            summary = update(
                student, anchor, optimizer, tensorizer, results, state, rng
            )
            roots = [r for g in results for r in g["roots"]]
            counts = {k: v for k, v in summary.items() if isinstance(v, int)}
            counts.update(
                games=sum("history" in g for g in results), errors=len(errors)
            )
            totals = Counter(state["totals"])
            totals.update(counts)
            state.update(iteration=i, totals=dict(totals))
            tmp = root / "labels" / f"{i:06d}.tmp"
            with gzip.open(tmp, "wt", compresslevel=2) as f:
                for game in results:
                    print(json.dumps(game, separators=(",", ":")), file=f)
            tmp.replace(root / "labels" / f"{i:06d}.jsonl.gz")
            row = {
                "iteration": i,
                "seconds": time.monotonic() - then,
                "time": time.time(),
                "totals": dict(totals),
                "errors": errors,
                "modes": dict(Counter(g["mode"] for g in results)),
                "focus_roots": sum(
                    r["seat"] == g["focus"]
                    for g in results
                    if g["mode"] == "focus"
                    for r in g["roots"]
                ),
                "simulations": sum(
                    r["search_steps"] + r["validation_steps"] for r in roots
                ),
                "divergences": sum(r["divergences"] for r in roots),
                **summary,
            }
            atomic_json(root / "metrics" / f"{i:06d}.json", row)
            checkpoint()
            print(json.dumps(row), flush=True)
            if not stopping() and i % args.eval_every == 0:
                assess(pool)
        if (
            not stopping()
            and not (root / f"evaluation-{state['iteration']:06d}.json").exists()
        ):
            assess(pool)
    atomic_json(
        root / "status.json",
        {
            "reason": "signal" if stop else ("STOP" if stopping() else "budget"),
            "iteration": state["iteration"],
            "finished": time.time(),
            "totals": state["totals"],
        },
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--run-dir", required=True, type=Path)
    p.add_argument("--prior", default=Path("runs/study-v5-combo-20261212"), type=Path)
    p.add_argument("--data", default="data")
    p.add_argument("--initial", type=Path)
    p.add_argument("--resume", action="store_true")
    p.add_argument("--minutes", type=float, default=720.0)
    p.add_argument("--seed", type=int, default=20261214)
    for k, v in {
        "threads": 4,
        "workers": 32,
        "games": 48,
        "iterations": 10000,
        "eval_every": 25,
        "eval_groups": 72,
        **asdict(Budget()),
    }.items():
        p.add_argument("--" + k.replace("_", "-"), type=int, default=v)
    args = p.parse_args()
    if args.samples < 2 or any(
        v <= 0 for k, v in vars(args).items() if type(v) in (int, float) and k != "seed"
    ):
        p.error("positive budgets and at least two validation worlds required")
    root = args.run_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    with (root / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        study(args, root)


if __name__ == "__main__":
    main()
