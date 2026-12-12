"""Continuous student-vs-bot PPO with asynchronous expert annotations.

Run with ``python -m hearth_env.training.adaptive --help``. The teacher never
changes a recorded action: delayed labels are supervised data, not PPO actions.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import random
import time
from dataclasses import asdict
from pathlib import Path

import torch

from hearth_env import HearthEnv

from .catalog import CardCatalog
from .checkpoint import load_checkpoint, save_checkpoint
from .config import ModelConfig, TrainConfig
from .decks import Deck, DeckPool, match_config
from .distribution import policy_logits
from .evaluate import Evaluation, paired_configurations, paired_evaluate
from .learn import _sample_batch, imitation_loss, train_batch
from .manifests import load_split_paths, write_deck_split
from .model import HearthQNetwork
from .ppo import build_ppo_experiences, train_ppo_epochs
from .rollout import ParallelCollector, RolloutJob
from .teacher import TeacherQueue
from .tensorize import Tensorizer
from .trajectory import write_episodes


def emit(path, event):
    event = {"time": time.time(), **event}
    with path.open("a") as output:
        output.write(json.dumps(event) + "\n")
    print(json.dumps(event), flush=True)


@torch.no_grad()
def label_metrics(model, tensorizer, samples, batch_size=16):
    model.eval()
    loss, correct = 0.0, 0
    for start in range(0, len(samples), batch_size):
        chunk = samples[start : start + batch_size]
        batch, _, _, _ = _sample_batch(
            chunk, tensorizer, str(next(model.parameters()).device)
        )
        losses, matches = imitation_loss(policy_logits(model(batch), batch), chunk)
        loss += float(losses.sum())
        correct += int(matches.sum())
    return {
        "samples": len(samples),
        "loss": loss / max(len(samples), 1),
        "accuracy": correct / max(len(samples), 1),
    }


def evaluate(
    collector,
    env,
    checkpoint,
    matches,
    seed,
    *,
    episode_path=None,
    policy=None,
    opponent=None,
):
    """``policy`` adds options to the model's rollout spec, e.g. ``lookahead``.

    ``opponent`` is the rollout spec of the other seat, the heuristic bot
    unless given.
    """
    jobs, seats = [], []
    opponent = opponent or {"kind": "heuristic"}
    for i, base in enumerate(matches):
        for config, seat in paired_configurations(base):
            seats.append(seat)
            policies = [dict(opponent), dict(opponent)]
            policies[seat] = {
                "kind": "model",
                "checkpoint": str(checkpoint),
                "sample": False,
                **(policy or {}),
            }
            jobs.append(RolloutJob(config, seed + i, tuple(policies)))
    episodes = collector.collect(jobs)
    result = paired_evaluate(
        env, lambda _: None, lambda _: None, matches, seed=seed, episodes=episodes
    )
    summary = result.summary()
    summary["pair_scores"] = result.paired_scores
    by_class = {}
    for job, seat, episode in zip(jobs, seats, episodes, strict=True):
        if episode_path is not None:
            episode.update(
                source="model_evaluation",
                split="validation",
                held_out_evaluation=True,
                training_seats=[],
                evaluation_seats=[seat],
                checkpoint=str(checkpoint),
            )
        bucket = by_class.setdefault(job.match_config["classes"][seat], Evaluation())
        bucket.health.add(episode, controlled_seats={seat})
        bucket.record(None if episode["truncated"] else episode["rewards"][seat])
    summary["by_class"] = {key: value.summary() for key, value in by_class.items()}
    summary["valid"] = summary["truncated"] == 0
    if episode_path is not None:
        write_episodes(episode_path, episodes, append=False)
    return summary


def run(args):
    directory = Path(args.run_dir).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    # A second process must never reclaim the first process's teacher requests.
    with (directory / "run.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _run(args, directory)


def deck_paths(directory, scope):
    """Heuristic-demonstration eligibility is not expert-label eligibility."""
    return [
        p
        for p in sorted(Path(directory).glob("*.json"))
        if (
            Deck.from_file(p).bc_eligible
            if scope == "heuristic"
            else Deck.from_file(p).strategy != "combo"
        )
    ]


def _run(args, directory):
    torch.set_num_threads(args.threads)
    torch.manual_seed(args.seed)
    rng = random.Random(args.seed)
    data = Path(args.data).resolve()
    old_manifest = (
        json.loads((directory / "manifest.json").read_text()) if args.resume else {}
    )
    old_scope = old_manifest.get("arguments", {}).get("deck_scope", "heuristic")
    scope = args.deck_scope or (old_scope if args.resume else "regular")
    if args.resume and scope != old_scope:
        raise ValueError(
            "deck scope is frozen; use a new run directory to change coverage"
        )
    args.deck_scope = scope
    paths = deck_paths(args.decks, scope)
    if not paths:
        raise ValueError("no eligible decks")
    base = match_config(Deck.from_file(paths[0]), Deck.from_file(paths[0]))
    env = HearthEnv(data, base, max_steps=args.max_steps, history_limit=96)
    catalog = CardCatalog.build(env.card_catalog, env.pack_hash)
    split_path = directory / "splits" / "deck_split_manifest.json"
    latest = directory / "latest.pt"
    if args.resume != latest.exists():
        raise ValueError(
            "use a new run directory, or --resume for an existing checkpoint"
        )
    if not split_path.exists():
        write_deck_split(paths, split_path.parent, catalog, seed=args.seed)
    train_decks = [Deck.from_file(p) for p in load_split_paths(split_path, "train")]
    validation_decks = [
        Deck.from_file(p) for p in load_split_paths(split_path, "validation")
    ]
    pool = DeckPool(
        catalog,
        train_decks,
        seed=args.seed,
        curated_probability=1,
        perturb_probability=0,
    )
    validation_pool = DeckPool(
        catalog,
        validation_decks,
        seed=args.seed + 1,
        curated_probability=1,
        perturb_probability=0,
    )
    train_config = TrainConfig(
        device="cpu",
        seed=args.seed,
        batch_size=args.batch_size,
        amp=False,
        ppo_epochs=1,
        ppo_learning_rate=args.learning_rate,
        ppo_bc_coefficient=args.bc_coefficient,
        weight_decay=0.01,
    )
    payload = {}
    if args.resume:
        model, payload = load_checkpoint(latest, catalog, strict_pack=True)
        old = json.loads((directory / "manifest.json").read_text())
        # Work budget may grow; policy/data and optimization settings are frozen.
        for key in (
            "seed",
            "decks",
            "data",
            "batch_size",
            "learning_rate",
            "bc_coefficient",
            "max_steps",
        ):
            if old["arguments"][key] != vars(args)[key]:
                raise ValueError(f"resume changes frozen setting: {key}")
        if old["arguments"]["episodes"] != args.episodes:
            raise ValueError("resume changes episodes and would reuse parent seeds")
    else:
        model = HearthQNetwork(
            catalog, ModelConfig(allow_concede=False, extended_semantics=True)
        )
        manifest = {
            "arguments": vars(args),
            "engine_build": env.engine_build,
            "pack_hash": env.pack_hash,
            "model": model.config.to_dict(),
            "train_config": train_config.to_dict(),
            "mode": "asynchronous_annotations_student_vs_rust_bot",
            "eval_seed": args.seed + 10**12,
            "teacher_validation_seed": args.seed + 2 * 10**12,
            "training_decks": len(train_decks),
            "validation_decks": len(validation_decks),
            "fresh_parameters": sum(p.numel() for p in model.parameters()),
        }
        (directory / "manifest.json").write_text(json.dumps(manifest, indent=2))
        save_checkpoint(directory / "initial.pt", model, catalog, phase="initial")
    tensorizer = Tensorizer(catalog, model.config)
    optimizer = torch.optim.AdamW(
        model.parameters(),
        lr=args.learning_rate,
        weight_decay=train_config.weight_decay,
    )
    if args.resume:
        optimizer.load_state_dict(payload["optimizer"])
        rng.setstate(payload["rng_state"])
        pool.rng.setstate(payload["pool_rng_state"])
        torch.set_rng_state(payload["torch_rng_state"])
    iteration = int(payload.get("iteration", 0))
    step = int(payload.get("step", 0))
    seen_labels = set(payload.get("seen_labels", []))
    metrics_path = directory / "metrics.jsonl"
    teacher = TeacherQueue(
        directory / "teacher",
        workers=args.teacher_workers,
        budget=args.teacher_budget,
        timeout=args.teacher_timeout,
    )
    matches_path = directory / "evaluation_matches.json"
    if not matches_path.exists():
        matches_path.write_text(
            json.dumps(
                [validation_pool.sample_match() for _ in range(args.eval_groups)]
            )
        )
    matches = json.loads(matches_path.read_text())
    collector = ParallelCollector(
        data,
        base,
        workers=args.workers,
        max_steps=args.max_steps,
        history_limit=96,
        failure_dir=directory / "failures",
    )
    started = time.monotonic()

    def checkpoint():
        save_checkpoint(
            latest,
            model,
            catalog,
            optimizer=optimizer,
            step=step,
            phase="adaptive",
            extra_state={
                "iteration": iteration,
                "rng_state": rng.getstate(),
                "pool_rng_state": pool.rng.getstate(),
                "torch_rng_state": torch.get_rng_state(),
                "seen_labels": sorted(seen_labels),
            },
        )

    try:
        teacher.start()
        if not args.resume:
            checkpoint()
            emit(
                metrics_path,
                {
                    "event": "baseline",
                    "evaluation": evaluate(
                        collector,
                        env,
                        directory / "initial.pt",
                        matches,
                        args.seed + 10**12,
                    ),
                },
            )
        while (
            iteration < args.iterations
            and time.monotonic() - started < args.max_minutes * 60
        ):
            actor = directory / "actors" / f"actor-{iteration:06d}.pt"
            save_checkpoint(actor, model, catalog, step=step, phase="actor")
            jobs = []
            for index in range(args.episodes):
                seat = rng.randrange(2)
                specs = [{"kind": "heuristic"}, {"kind": "heuristic"}]
                specs[seat] = {
                    "kind": "model",
                    "checkpoint": str(actor),
                    "sample": True,
                    "train": True,
                }
                jobs.append(
                    RolloutJob(
                        pool.sample_match(),
                        args.seed + iteration * args.episodes + index,
                        tuple(specs),
                        teacher_candidates=args.candidates,
                    )
                )
            episodes = collector.collect(jobs)
            if iteration % 4 == 0:
                validation_config = matches[(iteration // 4) % len(matches)]
                validation_specs = (
                    {"kind": "model", "checkpoint": str(actor), "sample": True},
                    {"kind": "heuristic"},
                )
                validation_job = RolloutJob(
                    validation_config,
                    args.seed + 2 * 10**12 + iteration,
                    validation_specs,
                    teacher_candidates=args.candidates,
                )
                validation_episode = collector.collect([validation_job])[0]
                validation_episode.update(
                    source="adaptive_training", training_seats=[], split="validation"
                )
                for item in validation_episode["steps"]:
                    if "teacher_request" in item:
                        key, status = teacher.submit(
                            item.pop("teacher_request"),
                            {
                                "decision": item["decision"],
                                "self_deck": validation_config["decks"][0],
                                "split": "validation",
                                "parent_seed": validation_job.seed,
                                "actor_checkpoint": str(actor),
                                "query": item["query"],
                            },
                            priority=2.0,
                        )
                        item["teacher"] = {"key": key, "status": status}
                write_episodes(
                    directory / "validation" / f"iteration-{iteration:06d}.jsonl.gz",
                    [validation_episode],
                    append=False,
                )
            annotated = []
            submitted = 0
            for job, episode in zip(jobs, episodes, strict=True):
                seats = {i for i, spec in enumerate(job.policies) if spec.get("train")}
                episode.update(
                    source="adaptive_training",
                    training_seats=sorted(seats),
                    actor_checkpoint=str(actor),
                    split="train",
                )
                annotated.append((episode, seats))
                # Complete parent games are assigned to one split. Validation
                # games below use separate decks/seeds and never enter PPO.
                for item in episode["steps"]:
                    if "teacher_request" not in item:
                        continue
                    seat = item["decision"]["actor_seat"]
                    sample = {
                        "decision": item["decision"],
                        "self_deck": job.match_config["decks"][seat],
                        "split": "train",
                        "parent_seed": job.seed,
                        "actor_checkpoint": str(actor),
                        "query": item["query"],
                        "student_action": item["action_index"],
                    }
                    key, status = teacher.submit(
                        item.pop("teacher_request"),
                        sample,
                        priority=item["query"]["entropy"],
                    )
                    item["teacher"] = {"key": key, "status": status}
                    submitted += status == "submitted"
            write_episodes(
                directory / "rollouts" / f"iteration-{iteration:06d}.jsonl.gz",
                episodes,
                append=False,
            )
            experiences = build_ppo_experiences(
                annotated, model, tensorizer, train_config, device="cpu"
            )
            if not experiences:
                raise RuntimeError(
                    "no complete student trajectories; inspect saved rollouts"
                )
            labels = teacher.samples()
            supervised = [sample for _, sample in labels]
            # Frozen actor verification happens before either PPO or BC changes weights.
            metrics = train_ppo_epochs(
                model,
                optimizer,
                tensorizer,
                experiences,
                train_config,
                device="cpu",
                rng=rng,
                auxiliary_samples=supervised,
            )
            step += metrics.updates
            new_labels = [
                (key, sample)
                for key, sample in teacher.samples()
                if key not in seen_labels
            ]
            if new_labels:
                replay = [sample for _, sample in teacher.samples()]
                recent = [sample for _, sample in new_labels]
                model.eval()
                for _ in range(args.bc_updates):
                    samples = rng.choices(recent, k=max(1, args.batch_size // 2))
                    samples += rng.choices(replay, k=args.batch_size - len(samples))
                    train_batch(
                        model,
                        optimizer,
                        tensorizer,
                        samples,
                        train_config,
                        "cpu",
                        behavior_clone=True,
                    )
                    step += 1
                seen_labels.update(key for key, _ in new_labels)
            iteration += 1
            checkpoint()
            emit(
                metrics_path,
                {
                    "event": "update",
                    "iteration": iteration,
                    "learner_steps": step,
                    "episodes": len(episodes),
                    "teacher_submitted": submitted,
                    "teacher_consumed": len(seen_labels),
                    "teacher": teacher.summary(),
                    "ppo": asdict(metrics),
                },
            )
            if iteration % args.eval_every == 0:
                emit(
                    metrics_path,
                    {
                        "event": "evaluation",
                        "iteration": iteration,
                        "evaluation": evaluate(
                            collector, env, latest, matches, args.seed + 10**12
                        ),
                    },
                )
            if args.stop_after_budget:
                summary = teacher.summary()
                states = summary["states"]
                if (
                    summary["calls"] >= args.teacher_budget
                    and not states.get("running", 0)
                    and not states.get("pending", 0)
                ):
                    break
            for future in teacher.futures:
                if future.done():
                    future.result()
        # Finish in-flight calls, leave unstarted requests durable for --resume.
        teacher.close()
        labels = teacher.samples()
        fresh = [(k, s) for k, s in labels if k not in seen_labels]
        if fresh:
            for _ in range(args.bc_updates):
                train_batch(
                    model,
                    optimizer,
                    tensorizer,
                    rng.choices([s for _, s in labels], k=args.batch_size),
                    train_config,
                    "cpu",
                    behavior_clone=True,
                )
                step += 1
            seen_labels.update(k for k, _ in fresh)
        checkpoint()
        validation_samples = [s for _, s in teacher.samples("validation")]
        initial, _ = load_checkpoint(
            directory / "initial.pt", catalog, strict_pack=True
        )
        final = {
            "event": "final",
            "iteration": iteration,
            "learner_steps": step,
            "teacher_consumed": len(seen_labels),
            "teacher": teacher.summary(),
            "training_labels": label_metrics(model, tensorizer, [s for _, s in labels]),
            "validation_labels": label_metrics(model, tensorizer, validation_samples),
            "initial_validation_labels": label_metrics(
                initial, tensorizer, validation_samples
            ),
            "evaluation": evaluate(collector, env, latest, matches, args.seed + 10**12),
        }
        (directory / "result.json").write_text(json.dumps(final, indent=2))
        emit(metrics_path, final)
    finally:
        teacher.close()
        collector.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--data", default="data")
    parser.add_argument("--decks", default="decks/frozen_throne")
    parser.add_argument(
        "--deck-scope",
        choices=("regular", "heuristic"),
        help="new runs default to non-combo regular decks; resume preserves the saved scope",
    )
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--seed", type=int, default=20260907)
    parser.add_argument("--iterations", type=int, default=1000)
    parser.add_argument("--episodes", type=int, default=8)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--threads", type=int, default=2)
    parser.add_argument("--teacher-workers", type=int, default=2)
    parser.add_argument("--teacher-budget", type=int, default=1000)
    parser.add_argument("--teacher-timeout", type=int, default=180)
    parser.add_argument("--candidates", type=int, default=4)
    parser.add_argument("--max-minutes", type=float, default=480)
    parser.add_argument("--max-steps", type=int, default=1000)
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument("--learning-rate", type=float, default=3e-5)
    parser.add_argument("--bc-coefficient", type=float, default=1.0)
    parser.add_argument("--bc-updates", type=int, default=16)
    parser.add_argument("--eval-groups", type=int, default=16)
    parser.add_argument("--eval-every", type=int, default=10)
    parser.add_argument("--stop-after-budget", action="store_true")
    args = parser.parse_args()
    for key in (
        "workers",
        "threads",
        "episodes",
        "iterations",
        "teacher_workers",
        "teacher_budget",
        "teacher_timeout",
        "candidates",
        "batch_size",
        "bc_updates",
        "eval_groups",
        "eval_every",
    ):
        if getattr(args, key) < 1:
            parser.error(f"--{key.replace('_', '-')} must be positive")
    run(args)


if __name__ == "__main__":
    main()
