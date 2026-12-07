"""Matched continuation sweep. No teacher calls; frozen cached labels only.

python -m hearth_env.training.tuning prepare --directory runs/tuning-20260908
python -m hearth_env.training.tuning sweep --directory runs/tuning-20260908
"""
from __future__ import annotations

import argparse
import fcntl
import gzip
import hashlib
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path

import torch
from hearth_env import HearthEnv
from .adaptive import evaluate, label_metrics
from .catalog import CardCatalog
from .checkpoint import load_checkpoint, save_checkpoint
from .config import TrainConfig
from .decks import Deck
from .expert_replay import ExpertReplay
from .manifests import load_split_paths
from .ppo import build_ppo_experiences, train_ppo_epochs
from .rollout import ParallelCollector, RolloutJob
from .study import HOLDOUT, scheduled_matches
from .tensorize import Tensorizer
from .trajectory import TrainingSample, contains_excluded_cards, write_episodes

SEED = 20260909
BASE = dict(device="cpu", amp=False, seed=SEED, batch_size=32,
            ppo_epochs=4, ppo_learning_rate=3e-5, weight_decay=.01,
            excluded_cards=HOLDOUT)


def configurations():
    specs = [("baseline_e1", {"ppo_epochs": 1}), ("epochs2", {"ppo_epochs": 2}),
             ("epochs4", {}), ("epochs8", {"ppo_epochs": 8}),
             ("lr1e5", {"ppo_learning_rate": 1e-5}),
             ("lr1e4", {"ppo_learning_rate": 1e-4}),
             ("batch128", {"batch_size": 128}),
             ("kl01", {"target_kl": .01}), ("kl06", {"target_kl": .06}),
             ("entropy003", {"entropy_coefficient": .003}),
             ("entropy03", {"entropy_coefficient": .03}),
             ("gae95", {"gae_lambda": .95}),
             ("value1", {"value_coefficient": 1.0}),
             ("clip1", {"ppo_clip": .1}), ("clip3", {"ppo_clip": .3}),
             ("decay0001", {"weight_decay": .0001}),
             ("bc01", {"ppo_bc_coefficient": .1, "extra_uses": 32}),
             ("bc05", {"ppo_bc_coefficient": .5, "extra_uses": 32}),
             ("bc10", {"ppo_bc_coefficient": 1., "extra_uses": 32}),
             ("bc01_uses8", {"ppo_bc_coefficient": .1, "extra_uses": 8}),
             ("bc01_uses60", {"ppo_bc_coefficient": .1, "extra_uses": 60})]
    result = {}
    for name, overrides in specs:
        overrides = dict(overrides)
        kl, uses = overrides.pop("target_kl", .03), overrides.pop("extra_uses", 0)
        result[name] = dict(config=asdict(TrainConfig(**(BASE | overrides))),
                            target_kl=kl, extra_uses=uses)
    return result


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_json(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + f".tmp-{os.getpid()}")
    temporary.write_text(json.dumps(value, indent=2, allow_nan=False))
    temporary.replace(path)


def prepare(directory, origin):
    directory.mkdir(parents=True, exist_ok=True)
    if (directory / "plan.json").exists():
        raise ValueError("existing frozen plan; use sweep or a new directory")
    torch.set_num_threads(1)
    origin = origin.resolve()
    shutil.copy2(origin / "latest.pt", directory / "origin.pt")
    payload = torch.load(directory / "origin.pt", map_location="cpu", weights_only=False)
    prior = payload["expert_replay"]["uses"]
    rows, sources = [], {}
    for queue in ("adaptive", "audit", "validation"):
        db = origin / "teacher" / queue / "requests.sqlite3"
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as connection:
            records = connection.execute(
                "SELECT key, sample, answer FROM requests WHERE status='validated' ORDER BY key"
            ).fetchall()
        sources[queue] = dict(path=str(db), sha256=sha(db), labels=len(records))
        for key, sample, answer in records:
            sample, answer = json.loads(sample), json.loads(answer)
            expected = "validation" if queue == "validation" else "train"
            if sample["split"] != expected:
                raise ValueError("expert split mismatch")
            rows.append(dict(key=key, sample=sample, answer=answer, queue=queue,
                             prior_uses=prior.get(key, 0)))
    if len({r["key"] for r in rows}) != len(rows):
        raise ValueError("expert keys overlap")
    with gzip.open(directory / "labels.jsonl.gz", "wt") as output:
        for row in rows:
            output.write(json.dumps(row) + "\n")
    manifest = origin / "splits/deck_split_manifest.json"
    decks = {s: [Deck.from_file(p) for p in load_split_paths(manifest, s)]
             for s in ("train", "validation")}
    plan = dict(version=1, seed=SEED, origin=str(origin), origin_sha256=sha(directory / "origin.pt"),
                origin_iteration=payload["iteration"], sources=sources,
                labels_sha256=sha(directory / "labels.jsonl.gz"), split_manifest=str(manifest),
                split_manifest_sha256=sha(manifest), configurations=configurations(),
                episodes_per_iteration=32, screen_iterations=4, confirm_iterations=32,
                selection="baseline + epochs4 + top two non-BC + top BC by screen unseen score; deduplicate",
                teacher_calls=0, prior_expert_presentations=sum(r["prior_uses"] for r in rows),
                notes=["Development selection only; old final test is already consumed.",
                       "Extra replay counts are per branch, in addition to prior lifetime uses.",
                       "Short screens rank candidates; they do not establish superiority.",
                       "Same initial optimizer moments, overwritten per-arm learning rate and decay."],
                panels={stage: {s: scheduled_matches(decks[s], groups, SEED + offset + i)
                                 for i, s in enumerate(("train", "validation"))}
                        for stage, groups, offset in (("screen",18,100), ("confirm",72,200))})
    write_json(directory / "plan.json", plan)
    print(json.dumps({"arms": len(plan["configurations"]), "labels": len(rows),
                      "prior_presentations": plan["prior_expert_presentations"]}), flush=True)


def read_label_rows(directory):
    with gzip.open(directory / "labels.jsonl.gz", "rt") as source:
        rows = [json.loads(line) for line in source]
    validate_labels(rows)
    return rows


def read_labels(directory, *, expert_source="all"):
    if expert_source not in ("all", "legacy", "expanded"):
        raise ValueError("unknown expert source")
    rows = read_label_rows(directory)
    result = {"train": [], "validation": []}
    for row in rows:
        sample, label = row["sample"], row["answer"]["label"]
        if (sample["split"] == "train" and expert_source != "all"
                and row.get("expert_origin", "legacy") != expert_source):
            continue
        item = TrainingSample(sample["decision"], sample["self_deck"], label["action_index"],
                              0., acceptable_actions=tuple(label["acceptable_actions"]))
        result[sample["split"]].append((row["key"], item))
    return result


def validate_labels(rows):
    """Reject split leakage before any cached supervision reaches an update."""
    parents = {"train": set(), "validation": set()}
    keys = set()
    for row in rows:
        sample = row["sample"]
        split = sample["split"]
        if split not in parents or row["key"] in keys:
            raise ValueError("invalid expert split or duplicate expert key")
        keys.add(row["key"])
        parents[split].add(sample["parent_seed"])
        if split == "train" and contains_excluded_cards(sample, frozenset(HOLDOUT)):
            raise ValueError("holdout card in training expert sample")
    if parents["train"] & parents["validation"]:
        raise ValueError("expert parent game crosses training/validation split")


def arm(directory, name, iterations, stage, workers):
    torch.set_num_threads(1)
    torch.manual_seed(SEED)
    plan = json.loads((directory / "plan.json").read_text())
    for path, expected in ((directory / "origin.pt", plan["origin_sha256"]),
                           (directory / "labels.jsonl.gz", plan["labels_sha256"]),
                           (Path(plan["split_manifest"]), plan["split_manifest_sha256"])):
        if sha(path) != expected:
            raise ValueError(f"frozen input changed: {path}")
    spec = plan["configurations"][name]
    config = TrainConfig(**spec["config"])
    folder = directory / name
    folder.mkdir(exist_ok=True)
    with (folder / "run.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        decks = [Deck.from_file(p) for p in load_split_paths(plan["split_manifest"], "train")]
        env = HearthEnv("data", scheduled_matches(decks, 1, SEED)[0], history_limit=96)
        catalog = CardCatalog.build(env.card_catalog, env.pack_hash)
        latest = folder / "latest.pt"
        model, payload = load_checkpoint(latest if latest.exists() else directory / "origin.pt",
                                         catalog, strict_pack=True)
        iteration = payload.get("tuning_iteration", 0)
        if iteration > iterations:
            raise ValueError("cannot evaluate an earlier iteration with a later checkpoint")
        if iteration and payload.get("tuning_spec") != spec:
            raise ValueError("resume configuration changed")
        if iteration and payload.get("tuning_plan_sha256") != sha(directory / "plan.json"):
            raise ValueError("resume plan changed")
        optimizer = torch.optim.AdamW(model.parameters(), lr=config.ppo_learning_rate,
                                      weight_decay=config.weight_decay)
        optimizer.load_state_dict(payload["optimizer"])
        for group in optimizer.param_groups:
            group.update(lr=config.ppo_learning_rate, weight_decay=config.weight_decay)
        torch.set_rng_state(payload["torch_rng"])
        rng = random.Random(SEED)
        if iteration:
            rng.setstate(payload["tuning_rng"])
        labels = read_labels(directory, expert_source=spec.get("expert_source", "all"))
        replay = ExpertReplay(max_uses=max(spec["extra_uses"],1), seed=SEED,
                              state=payload.get("tuning_replay"))
        replay.add(labels["train"])
        tensorizer = Tensorizer(catalog, model.config)
        collector = ParallelCollector("data", env.match_config, workers=workers,
                                      history_limit=96, failure_dir=folder / "failures")
        totals = payload.get("tuning_totals", dict(games=0, decisions=0, available=0,
                            optimizer_samples=0, unique_optimizer_samples=0, early_stops=0))
        def checkpoint():
            save_checkpoint(latest, model, catalog, optimizer=optimizer, step=totals["optimizer_samples"],
                            phase="parameter_tuning", extra_state=dict(tuning_iteration=iteration,
                            tuning_spec=spec, tuning_rng=rng.getstate(), torch_rng=torch.get_rng_state(),
                            tuning_replay=replay.state(), tuning_totals=totals,
                            tuning_plan_sha256=sha(directory / "plan.json")))
        try:
            while iteration < iterations:
                started = time.monotonic()
                actor = folder / "actor.pt"
                save_checkpoint(actor, model, catalog, phase="tuning_actor")
                matches = scheduled_matches(decks, 32, SEED + iteration * 15485863)
                seat_rng = random.Random(SEED + iteration * 32452843)
                jobs = []
                for i, match in enumerate(matches):
                    seat = seat_rng.randrange(2)
                    specs = [{"kind":"heuristic"}, {"kind":"heuristic"}]
                    specs[seat] = dict(kind="model", checkpoint=str(actor), sample=True, train=True)
                    jobs.append(RolloutJob(match, 6*10**12 + SEED + iteration*32 + i, tuple(specs)))
                episodes = collector.collect(jobs)
                if any(e.get("error") or e.get("truncated") for e in episodes):
                    raise ValueError("training batch contains incomplete or failed games")
                annotated = []
                decisions = 0
                for job, episode in zip(jobs, episodes, strict=True):
                    seats = {s for s, p in enumerate(job.policies) if p.get("train")}
                    episode.update(source="adaptive_training", split="train", training_seats=sorted(seats),
                                   actor_iteration=iteration, tuning_arm=name)
                    decisions += sum(int(step["decision"]["actor_seat"]) in seats for step in episode["steps"])
                    annotated.append((episode, seats))
                write_episodes(folder / "rollouts" / f"iteration-{iteration:06d}.jsonl.gz", episodes, append=False)
                experiences = build_ppo_experiences(annotated, model, tensorizer, config, device="cpu")
                if not experiences:
                    raise ValueError("empty training batch")
                metrics = train_ppo_epochs(model, optimizer, tensorizer, experiences, config,
                            device="cpu", rng=rng, target_kl=spec["target_kl"],
                            kl_check=spec.get("kl_check", "minibatch"),
                            auxiliary_sampler=replay.take if spec["extra_uses"] else None)
                iteration += 1
                totals["games"] += len(episodes)
                totals["decisions"] += decisions
                totals["available"] += len(experiences)
                for field in ("optimizer_samples", "unique_optimizer_samples"):
                    totals[field] += getattr(metrics, field)
                totals["early_stops"] += int(metrics.early_stopped)
                event = dict(iteration=iteration, metrics=asdict(metrics), totals=dict(totals),
                             expert_extra=replay.summary() if spec["extra_uses"] else None,
                             excluded_parents=sum(contains_excluded_cards(e, frozenset(HOLDOUT)) for e in episodes),
                             seconds=time.monotonic()-started)
                # Per-iteration atomic files can safely be replaced after interrupted checkpointing.
                write_json(folder / f"metrics-{iteration:06d}.json", event)
                checkpoint()
                print(json.dumps(dict(arm=name, **event)), flush=True)
            if not latest.exists():
                checkpoint()
            result_path = folder / f"{stage}-{iteration:06d}.json"
            # Assessment weights must survive later continuation of latest.pt.
            frozen = folder / f"{stage}-{iteration:06d}.pt"
            if frozen.exists():
                if sha(frozen) != sha(latest):
                    raise ValueError("assessment checkpoint differs from current iteration")
            else:
                temporary = frozen.with_suffix(f".pt.tmp-{os.getpid()}")
                shutil.copy2(latest, temporary)
                temporary.replace(frozen)
            if result_path.exists():
                if json.loads(result_path.read_text())["checkpoint_sha256"] != sha(frozen):
                    raise ValueError("saved assessment refers to different weights")
                return
            evaluations = {}
            offset = 0 if stage == "screen" else 10**8
            for i, (split, matches) in enumerate(plan["panels"][stage].items()):
                evaluations[split] = evaluate(collector, env, frozen, matches,
                                    7*10**12 + SEED + offset + i*10**6,
                                    episode_path=folder / f"{stage}-{iteration:06d}-{split}.jsonl.gz")
                if not evaluations[split]["valid"] or evaluations[split]["health"]["errors"]:
                    raise ValueError("invalid evaluation")
            result = dict(arm=name, iteration=iteration, config=spec, totals=totals,
                          checkpoint_sha256=sha(frozen), checkpoint=str(frozen), evaluations=evaluations,
                          labels={s:label_metrics(model,tensorizer,[x for _,x in values])
                                  for s,values in labels.items()},
                          expert_extra=replay.summary() if spec["extra_uses"] else None)
            if plan.get("expanded_sources"):
                # Separate new-parent generalization from the old fixed validation set.
                all_labels = read_labels(directory)
                by_key = {key: sample for values in all_labels.values() for key, sample in values}
                groups = {}
                for row in read_label_rows(directory):
                    group = row.get("expert_origin", "legacy") + "_" + row["sample"]["split"]
                    groups.setdefault(group, []).append(by_key[row["key"]])
                result["label_groups"] = {g: label_metrics(model, tensorizer, values)
                                          for g, values in groups.items()}
            write_json(result_path, result)
            print(json.dumps(dict(arm=name, stage=stage,
                                 scores={s:r["score"] for s,r in evaluations.items()})), flush=True)
        finally:
            collector.close()


def run_many(directory, names, iterations, stage, parallel, workers):
    pending = list(names)
    running = []
    while pending or running:
        while pending and len(running) < parallel:
            name = pending.pop(0)
            folder = directory / name
            folder.mkdir(exist_ok=True)
            output = (folder / f"{stage}.log").open("a")
            command = [sys.executable, "-m", "hearth_env.training.tuning", "arm", "--directory", str(directory),
                       "--name", name, "--iterations", str(iterations), "--stage", stage, "--workers", str(workers)]
            process = subprocess.Popen(command, stdout=output, stderr=subprocess.STDOUT,
                                       env=os.environ | {"OMP_NUM_THREADS":"1", "MKL_NUM_THREADS":"1"})
            running.append((name, process, output))
            print(f"started {stage} {name} pid={process.pid}", flush=True)
        for item in list(running):
            name, process, output = item
            status = process.poll()
            if status is not None:
                output.close()
                running.remove(item)
                if status:
                    for _, other, _ in running:
                        other.terminate()
                    raise RuntimeError(f"{name} failed: inspect {directory/name/(stage+'.log')}")
                print(f"finished {stage} {name}", flush=True)
        time.sleep(1)


def sweep(directory, parallel, workers):
    with (directory / "sweep.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        plan = json.loads((directory / "plan.json").read_text())
        specs = plan["configurations"]
        selection_path = directory / "selection.json"
        if not selection_path.exists():
            run_many(directory, specs, plan["screen_iterations"], "screen", parallel, workers)
            results = [json.loads((directory/name/f"screen-{plan['screen_iterations']:06d}.json").read_text()) for name in specs]
            ranking = sorted(results, key=lambda r: (-r["evaluations"]["validation"]["score"], r["arm"]))
            pure = [r["arm"] for r in ranking if not specs[r["arm"]]["extra_uses"]][:2]
            bc = [r["arm"] for r in ranking if specs[r["arm"]]["extra_uses"]][:1]
            selected = list(dict.fromkeys(["baseline_e1", "epochs4", *pure, *bc]))
            write_json(selection_path, dict(selected=selected, ranking=[r["arm"] for r in ranking]))
        selected = json.loads(selection_path.read_text())["selected"]
        run_many(directory, selected, plan["confirm_iterations"], "confirm", parallel, workers)
        write_json(directory / "results.json", dict(plan_sha256=sha(directory / "plan.json"), selected=selected,
                   results=[json.loads((directory/name/f"confirm-{plan['confirm_iterations']:06d}.json").read_text()) for name in selected]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "arm", "sweep"))
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--origin", type=Path, default=Path("runs/study-terra-20260908"))
    parser.add_argument("--name")
    parser.add_argument("--iterations", type=int, default=4)
    parser.add_argument("--stage", choices=("screen", "confirm"), default="screen")
    parser.add_argument("--parallel", type=int, default=3)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    directory = args.directory.resolve()
    if args.parallel < 1 or args.workers < 1:
        parser.error("parallel and workers must be positive")
    if args.command == "prepare":
        prepare(directory, args.origin)
    elif args.command == "arm":
        arm(directory, args.name, args.iterations, args.stage, args.workers)
    else:
        sweep(directory, args.parallel, args.workers)


if __name__ == "__main__":
    main()
