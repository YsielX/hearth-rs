"""Replay an adaptive run's matchmaking schedule with PPO and no expert labels."""

from __future__ import annotations

import argparse
import json
import random
from dataclasses import asdict
from pathlib import Path

import torch

from hearth_env import HearthEnv

from .adaptive import emit, evaluate
from .catalog import CardCatalog
from .checkpoint import load_checkpoint, save_checkpoint
from .config import TrainConfig
from .ppo import build_ppo_experiences, train_ppo_epochs
from .rollout import ParallelCollector, RolloutJob
from .tensorize import Tensorizer
from .trajectory import read_episodes, write_episodes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-run", required=True)
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--iterations", type=int, required=True)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    if args.iterations < 1 or args.workers < 1:
        parser.error("iterations and workers must be positive")
    source, output = Path(args.source_run).resolve(), Path(args.run_dir).resolve()
    output.mkdir(parents=True, exist_ok=False)
    manifest = json.loads((source / "manifest.json").read_text())
    config = TrainConfig(**manifest["train_config"])
    config.ppo_bc_coefficient = 0
    torch.set_num_threads(2)
    torch.manual_seed(config.seed)
    rng = random.Random(config.seed)
    paths = [
        source / "rollouts" / f"iteration-{i:06d}.jsonl.gz"
        for i in range(args.iterations)
    ]
    if not all(p.exists() for p in paths):
        raise ValueError(
            "source run has not finished the requested sampling iterations"
        )
    base = next(read_episodes([paths[0]]))["match_config"]
    env = HearthEnv(
        manifest["arguments"]["data"],
        base,
        history_limit=96,
        max_steps=manifest["arguments"]["max_steps"],
    )
    catalog = CardCatalog.build(env.card_catalog, env.pack_hash)
    model, _ = load_checkpoint(source / "initial.pt", catalog, strict_pack=True)
    tensorizer = Tensorizer(catalog, model.config)
    optimizer = torch.optim.AdamW(
        model.parameters(),
        lr=config.ppo_learning_rate,
        weight_decay=config.weight_decay,
    )
    latest = output / "latest.pt"
    (output / "manifest.json").write_text(
        json.dumps(
            {
                "source_run": str(source),
                "iterations": args.iterations,
                "train_config": config.to_dict(),
                "control": "identical initial parameters, decks, seats, game and policy seeds; no teacher",
                "note": "game states diverge when policies choose different actions",
            },
            indent=2,
        )
    )
    steps = 0
    with ParallelCollector(
        manifest["arguments"]["data"],
        base,
        workers=args.workers,
        history_limit=96,
        max_steps=manifest["arguments"]["max_steps"],
        failure_dir=output / "failures",
    ) as collector:
        for iteration, path in enumerate(paths):
            actor = output / "actor.pt"
            save_checkpoint(actor, model, catalog, phase="control_actor", step=steps)
            jobs = []
            for original in read_episodes([path]):
                specs = [{"kind": "heuristic"}, {"kind": "heuristic"}]
                (seat,) = original["training_seats"]
                specs[seat] = {
                    "kind": "model",
                    "checkpoint": str(actor),
                    "sample": True,
                    "train": True,
                }
                jobs.append(
                    RolloutJob(original["match_config"], original["seed"], tuple(specs))
                )
            episodes = collector.collect(jobs)
            annotated = [
                (
                    episode,
                    {i for i, spec in enumerate(job.policies) if spec.get("train")},
                )
                for episode, job in zip(episodes, jobs, strict=True)
            ]
            write_episodes(output / "rollouts" / path.name, episodes, append=False)
            experiences = build_ppo_experiences(
                annotated, model, tensorizer, config, device="cpu"
            )
            metrics = train_ppo_epochs(
                model, optimizer, tensorizer, experiences, config, device="cpu", rng=rng
            )
            steps += metrics.updates
            save_checkpoint(
                latest,
                model,
                catalog,
                optimizer=optimizer,
                step=steps,
                phase="ppo_control",
            )
            emit(
                output / "metrics.jsonl",
                {"event": "update", "iteration": iteration + 1, "ppo": asdict(metrics)},
            )
        matches = json.loads((source / "evaluation_matches.json").read_text())
        # Actor N is the teacher-trained model after N completed updates.
        treatment_path = source / "actors" / f"actor-{args.iterations:06d}.pt"
        if not treatment_path.exists():
            raise ValueError("wait for source run to publish the comparison checkpoint")
        control = evaluate(collector, env, latest, matches, manifest["eval_seed"])
        treatment = evaluate(
            collector, env, treatment_path, matches, manifest["eval_seed"]
        )
        result = {
            "iterations": args.iterations,
            "control": control,
            "with_teacher": treatment,
            "control_checkpoint": str(latest),
            "teacher_checkpoint": str(treatment_path),
        }
        (output / "result.json").write_text(json.dumps(result, indent=2))
        emit(output / "metrics.jsonl", {"event": "comparison", **result})


if __name__ == "__main__":
    main()
