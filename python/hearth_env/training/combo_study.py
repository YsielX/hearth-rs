"""Independent open-pool dynamics and reverse curriculum study, on CPU."""

from __future__ import annotations

import argparse
import fcntl
import gzip
import hashlib
import json
import random
import signal
import time
from dataclasses import asdict
from pathlib import Path

import torch
from torch.nn import functional as F

from hearth_env import HearthEnv

from . import tactics
from .adaptive import evaluate
from .catalog import CardCatalog
from .checkpoint import load_checkpoint, save_checkpoint
from .combo_curriculum import Options, digest, replay, seed, unpack, work
from .decks import Deck, match_config
from .exploration import STATE, Dynamics, diverse_indices
from .manifests import archetype_labels, load_split_paths
from .rollout import ParallelCollector
from .sequence_train import sequence_losses
from .study import initial_model, scheduled_matches
from .tensorize import Tensorizer, collate


def atomic_json(path, record):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=2))
    tmp.replace(path)


def fit_world(world, optimizer, examples, memory, steps):
    data = torch.cat([x["examples"] for x in examples if "examples" in x])
    if not len(data):
        raise ValueError("no public transitions collected")
    # A legal beam can have hundreds of edges while a lab trace has just
    # a few. Reserve equal replay capacity for the two sources.
    history = {}
    for kind in ("lab", "normal"):
        rows = [
            r["examples"] for r in examples if r["kind"] == kind and "examples" in r
        ]
        if kind in memory:
            rows.insert(0, memory[kind])
        if rows and any(len(row) for row in rows):
            history[kind] = torch.cat(rows)[-4096:].clone()
    loss_sum = 0.0
    world.train()
    with torch.no_grad():
        prediction = world(data[:, :-STATE]).mean(0)
        before = float(F.smooth_l1_loss(prediction, data[:, -STATE:]))
    for _ in range(steps):
        sample = torch.cat(
            [
                items[torch.randint(len(items), (128 // len(history),))]
                for items in history.values()
            ]
        )
        loss = world.loss(sample[:, :-STATE], sample[:, -STATE:])
        optimizer.zero_grad(set_to_none=True)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(world.parameters(), 1.0, error_if_nonfinite=True)
        optimizer.step()
        loss_sum += float(loss.detach())
    world.eval()
    return history, {
        "loss": loss_sum / steps,
        "pre_update_loss": before,
        "examples": len(data),
        "lab_examples": sum(
            len(r["examples"])
            for r in examples
            if r["kind"] == "lab" and "examples" in r
        ),
    }


def fit_actor(actor, optimizer, tensorizer, labels):
    if not labels:
        return {}
    # Only compare the two actions for which we have paired terminal evidence.
    actor.eval()
    inputs = []
    for sample in labels:
        d = sample["decision"]
        assert sample["hash"] == digest(d)
        inputs.append(tensorizer.encode(d, sample["match"]["decks"][d["actor_seat"]]))
    batch = collate(inputs)
    logits, _, aux = actor.evaluate(batch, sequence=True)
    num = len(labels[0]["validation"])
    scores = logits.new_full((*logits.shape, num), float("nan"))
    for row, sample in enumerate(labels):
        for idx, outcomes in sample["outcomes"].items():
            scores[row, int(idx)] = torch.tensor(outcomes)
    q, pi = sequence_losses(logits, aux["sequence"], scores)
    optimizer.zero_grad(set_to_none=True)
    (pi + q).backward()
    norm = torch.nn.utils.clip_grad_norm_(
        actor.parameters(), 1.0, error_if_nonfinite=True
    )
    optimizer.step()
    return {
        "policy_loss": float(pi.detach()),
        "q_loss": float(q.detach()),
        "norm": float(norm),
        "size": len(labels),
    }


def update_archive(archive, results, world, rng, limit):
    candidates = archive + [pair for r in results for pair in r.get("starts", [])]
    # Bound CPU and memory even with a large batch. Re-embed after each fit.
    unique = {rec["hash"]: (x, rec) for x, rec in candidates}
    if len(unique) <= limit:
        return list(unique.values())
    pool = rng.sample(list(unique.values()), min(len(unique), 4 * limit))
    z = world.embed(torch.stack([x for x, _ in pool]))
    return [pool[i] for i in diverse_indices(z, None, limit, rng)]


def check_label(env, entry, allowed):
    """A student example must replay from an ordinary, training-only deal."""
    match = entry["match"]
    if any(tuple(d) not in allowed for d in match["decks"]):
        raise ValueError("non-training deck in curriculum")
    d = replay(env, match, entry["seed"], entry["prefix"])
    if digest(d) != entry["hash"] or digest(entry["decision"]) != entry["hash"]:
        raise ValueError("not a normally reachable decision")
    a, b = entry["move"], entry["baseline"]
    if a == b or any(
        i < 0 or i >= len(d["actions"]) or d["actions"][i]["kind"] == "concede"
        for i in (a, b)
    ):
        raise ValueError("unsupported preference")
    x, y = (entry["outcomes"][i] for i in (a, b))
    if (
        not len(x)
        == len(y)
        == len(entry["validation"])
        == len(set(entry["validation"]))
        or set(entry["outcomes"]) != {a, b}
        or any(v not in (-1, 0, 1) for v in [*x, *y])
        or any(u < v for u, v in zip(x, y))
        or sum(u > v for u, v in zip(x, y)) < 2
    ):
        raise ValueError("unverified preference")


def make_jobs(run, i, rng, args, options, decks, labels, archive, rewinds):
    cfgs = scheduled_matches(decks, args.lab + args.games, seed(rng), labels)
    jobs = []
    for index, match in enumerate(cfgs):
        lab = index < args.lab
        recipe = None
        if lab and index % 3 == 2 and archive:
            recipe = rng.choice(archive)[1]
        if not lab and (index - args.lab) % 3 == 2 and rewinds:
            recipe = rewinds.pop(0)
        jobs.append(
            (
                str(run),
                i,
                index,
                seed(rng),
                "lab" if lab else "normal",
                match,
                recipe,
                options,
            )
        )
    return jobs


def run(args):
    root = args.run_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    with (root / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return study(args, root)


def study(args, root):
    torch.set_num_threads(args.threads)
    torch.manual_seed(args.seed)
    rng = random.Random(args.seed)
    options = Options(**{k: getattr(args, k) for k in Options.__dataclass_fields__})
    train, val = (
        [Deck.from_file(p) for p in load_split_paths(args.split, part)]
        for part in ("train", "validation")
    )
    allowed = {tuple(d.cards) for d in train}
    if {tuple(d.cards) for d in val} & allowed:
        raise ValueError("validation overlaps training")
    train_groups = archetype_labels(train)
    validation = scheduled_matches(
        val, args.eval_groups, args.seed + 100, archetype_labels(val)
    )
    env = HearthEnv(args.data, match_config(train[0], train[0]), history_limit=96)
    catalog = CardCatalog.build(env.card_catalog, env.pack_hash)
    cases = tactics.cases(tactics.FIXTURES / "combos.jsonl")
    settings = {
        k: str(v) if isinstance(v, Path) else v
        for k, v in vars(args).items()
        if k
        not in (
            "resume",
            "workers",
            "threads",
            "minutes",
            "iterations",
            "run_dir",
            "initial",
        )
    }
    settings.update(
        format_version=1,
        engine=env.engine_build,
        pack=env.pack_hash,
        split_sha256=hashlib.sha256(args.split.read_bytes()).hexdigest(),
    )
    latest = root / "latest.pt"
    manifest = root / "manifest.json"
    if args.resume:
        if args.initial:
            raise ValueError("resume loads latest.pt, omit --initial")
        original = json.loads(manifest.read_text())
        if settings != original["settings"]:
            raise ValueError("resume changes experiment settings")
        actor, saved = load_checkpoint(latest, catalog, strict_pack=True)
        state = saved["experiment"]
    else:
        if latest.exists() or manifest.exists():
            raise ValueError("choose a new run directory or --resume")
        if not args.initial:
            raise ValueError("fresh study requires --initial")
        actor, source = initial_model(catalog, args.initial, data=args.data)
        actor.enable_sequence_head()
        state = {
            "iteration": 0,
            "archive": [],
            "rewinds": [],
            "labels": [],
            "memory": {},
            "totals": {
                "accepted": 0,
                "actor_updates": 0,
                "world_examples": 0,
                "errors": 0,
            },
        }
        atomic_json(
            manifest,
            {
                "settings": settings,
                "initial": source,
                "train": len(train),
                "validation": len(val),
                "started": time.time(),
                "workers": args.workers,
                "limits": [args.iterations, args.minutes],
            },
        )
        save_checkpoint(root / "initial.pt", actor, catalog, phase="initial")
    world = Dynamics()
    optimizer = torch.optim.AdamW(world.parameters(), lr=1e-3)
    for name, p in actor.named_parameters():
        p.requires_grad_(name.startswith(("action_scorer.", "sequence_head.")))
    policy_optimizer = torch.optim.AdamW(
        [p for p in actor.parameters() if p.requires_grad], lr=args.lr
    )
    if args.resume:
        world.load_state_dict(state["world"])
        optimizer.load_state_dict(state["optimizer"])
        policy_optimizer.load_state_dict(saved["optimizer"])
        rng.setstate(state["random"])
        torch.set_rng_state(state["torch_rng"])
    actor.eval()
    tensorizer = Tensorizer(catalog, actor.config)
    for folder in ("labels", "metrics", "snapshots"):
        (root / folder).mkdir(exist_ok=True)
    stop = False

    def halt(*_):
        nonlocal stop
        stop = True

    def stopping():
        return stop or (root / "STOP").exists()

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, halt)

    def checkpoint():
        state.update(
            world=world.state_dict(),
            optimizer=optimizer.state_dict(),
            random=rng.getstate(),
            torch_rng=torch.get_rng_state(),
        )
        save_checkpoint(
            latest,
            actor,
            catalog,
            optimizer=policy_optimizer,
            step=state["iteration"],
            phase="combo_curriculum",
            extra_state={"experiment": state},
        )

    def assess(pool):
        i = state["iteration"]
        path = root / "snapshots" / f"step-{i:06d}.pt"
        save_checkpoint(path, actor, catalog, step=i, phase="combo_actor")
        combo = tactics.plain_score(pool, path, cases)
        val_score = evaluate(pool, env, path, validation, args.seed + 10**12)
        if not val_score["valid"]:
            raise ValueError("incomplete validation")
        row = {"iteration": i, "combo": combo, "validation": val_score}
        atomic_json(root / f"evaluation-{i:06d}.json", row)
        print(
            json.dumps(
                {
                    "event": "evaluation",
                    "iteration": i,
                    "combo": combo,
                    "score": val_score["score"],
                }
            ),
            flush=True,
        )

    start = time.monotonic()
    with ParallelCollector(
        args.data, env.match_config, workers=args.workers, history_limit=96
    ) as pool:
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
        if (
            not stopping()
            and not (root / f"evaluation-{state['iteration']:06d}.json").exists()
            and state["iteration"] % args.eval_every == 0
        ):
            assess(pool)
        while (
            state["iteration"] < args.iterations
            and not stopping()
            and time.monotonic() - start < args.minutes * 60
        ):
            then = time.monotonic()
            i = state["iteration"]
            save_checkpoint(
                root / "actor.pt", actor, catalog, step=i, phase="combo_actor"
            )
            archive = state["archive"]
            vectors = (
                torch.stack([x for x, _ in archive])
                if archive
                else torch.empty(0, STATE)
            )
            torch.save(
                {"iteration": i, "world": world.state_dict(), "archive": vectors},
                root / "sampling.pt",
            )
            jobs = make_jobs(
                root,
                i,
                rng,
                args,
                options,
                train,
                train_groups,
                archive,
                state["rewinds"],
            )
            results = [unpack(row) for row in pool.executor.map(work, jobs)]
            errors = [r for r in results if "error" in r]
            if len(errors) > max(2, len(jobs) // 5):
                raise RuntimeError(str(errors[:3]))
            new = [r["label"] for r in results if "label" in r]
            for item in new:
                check_label(env, item, allowed)
            state["rewinds"].extend(r["rewind"] for r in results if "rewind" in r)
            state["rewinds"] = state["rewinds"][-256:]
            state["memory"], dynamic = fit_world(
                world, optimizer, results, state["memory"], args.world_steps
            )
            state["archive"] = update_archive(
                archive, results, world, rng, args.archive
            )
            carry = rng.sample(state["labels"], min(len(state["labels"]), len(new)))
            state["labels"] = (state["labels"] + new)[-256:]
            actor_stats = []
            batch = new + carry
            rng.shuffle(batch)
            for j in range(0, len(batch), 16):
                actor_stats.append(
                    fit_actor(actor, policy_optimizer, tensorizer, batch[j : j + 16])
                )
            totals = state["totals"]
            totals["accepted"] += len(new)
            totals["world_examples"] += dynamic["examples"]
            totals["actor_updates"] += len(actor_stats)
            totals["errors"] += len(errors)
            state["iteration"] = i + 1
            with gzip.open(root / "labels" / f"{i + 1:06d}.jsonl.gz", "wt") as stream:
                for item in new:
                    print(
                        json.dumps({k: v for k, v in item.items() if k != "decision"}),
                        file=stream,
                    )
            record = {
                "iteration": i + 1,
                "time": time.time(),
                "seconds": time.monotonic() - then,
                "dynamics": dynamic,
                "actor": actor_stats,
                "totals": totals,
                "accepted": len(new),
                "changed_choice": sum(x["move"] != x["greedy"] for x in new),
                "refills": sum(r.get("refills", 0) for r in results),
                "offered": sum(r.get("offered", 0) for r in results),
                "cross_turn": sum(x["prior_turn"] for x in new),
                "immediate": sum(x["immediate"] for x in new),
                "prior_replays": sum(
                    r.get("revisited", False) for r in results if r["kind"] == "normal"
                ),
                "labs_replayed": sum(
                    r.get("revisited", False) for r in results if r["kind"] == "lab"
                ),
                "steps": sum(r.get("steps", 0) for r in results),
                "archive": len(state["archive"]),
                "proposals_won": sum(r.get("proposal_win", False) for r in results),
                "checked": sum(r.get("checks", 0) for r in results),
                "errors": errors,
            }
            atomic_json(root / "metrics" / f"{i + 1:06d}.json", record)
            checkpoint()
            print(json.dumps(record), flush=True)
            if not stopping() and (i + 1) % args.eval_every == 0:
                assess(pool)
        if not stopping() and state["iteration"] % args.eval_every:
            assess(pool)
        atomic_json(
            root / "status.json",
            {
                "iteration": state["iteration"],
                "totals": state["totals"],
                "reason": "signal" if stop else ("STOP" if stopping() else "budget"),
                "finished": time.time(),
            },
        )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--run-dir", required=True, type=Path)
    p.add_argument("--split", required=True, type=Path)
    p.add_argument("--initial", type=Path)
    p.add_argument("--data", default="data")
    p.add_argument("--resume", action="store_true")
    p.add_argument("--lr", type=float, default=5e-5)
    p.add_argument("--minutes", type=float, default=720)
    for key, value in dict(
        workers=12,
        threads=2,
        iterations=10000,
        lab=12,
        games=36,
        archive=256,
        seed=20261213,
        world_steps=16,
        eval_groups=12,
        eval_every=20,
        **asdict(Options()),
    ).items():
        p.add_argument("--" + key.replace("_", "-"), type=int, default=value)
    args = p.parse_args()
    if (
        min(
            v
            for k, v in vars(args).items()
            if type(v) in (float, int) and k not in ("mana", "seed")
        )
        <= 0
        or not 0 <= args.mana <= 30
        or args.samples < 2
    ):
        p.error(
            "positive budgets, at least two samples and 0 to 30 extra mana required"
        )
    run(args)


if __name__ == "__main__":
    main()
