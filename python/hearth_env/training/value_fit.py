"""Offline critic diagnostic: how predictable is the outcome from a decision?

PPO's advantage is only as good as its value estimate. This script fits a
fresh value network on recorded student decisions and their final results,
then compares it on unseen games with the value the online critic predicted
when each game was played. No new games are played and no policy is updated.

Reading the result:

* offline error clearly below the online critic's: the critic is the
  bottleneck, and a separately trained (or larger-batch) critic should help;
* both errors close to each other: the remaining variance is mostly hidden
  information and future play, which the observation cannot explain.

Running it with ``--tensor-schema 4`` and ``5`` on the same data also compares
the two state encodings on a dense supervised target.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import time
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import torch

from hearth_env import HearthEnv
from hearth_env._native import HearthEnv as NativeEnv

from .adaptive import deck_paths
from .catalog import CardCatalog
from .config import resolve_device
from .decks import Deck, match_config
from .model import HearthQNetwork, parameter_count
from .study import model_config
from .tensorize import Tensorizer, collate, move_batch, tensor_schema_version
from .trajectory import read_episodes

TURN_BUCKETS = ((0, "mulligan"), (4, "turn_1_4"), (8, "turn_5_8"), (10**9, "turn_9_plus"))


def is_holdout(run: str, seed: int, fraction: float) -> bool:
    """Whole games are assigned by a hash of their identity, never per decision."""
    digest = hashlib.blake2b(f"{run}\0{seed}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "little") / 2**64 < fraction


def shard_iteration(path: Path) -> int:
    return int(path.name.split("-")[1].split(".")[0])


def episode_decisions(episode: dict[str, Any]) -> list[dict[str, Any]]:
    """Student decisions of one finished game with its final result."""
    if episode.get("truncated") or episode.get("error") or not episode.get("terminated"):
        return []
    seats = set(episode.get("training_seats", []))
    decks = episode["match_config"]["decks"]
    rewards = episode["rewards"]
    output = []
    for step in episode["steps"]:
        seat = int(step["decision"]["actor_seat"])
        if seat not in seats:
            continue
        output.append(
            {
                "decision": step["decision"],
                "deck": list(decks[seat]),
                "target": float(rewards[seat]),
                "online": (step.get("behavior") or {}).get("value"),
            }
        )
    return output


def bucket(decision: dict[str, Any]) -> str:
    observation = decision["observation"]
    if observation.get("phase") == "mulligan":
        return "mulligan"
    # ``turn`` counts both players' turns.
    own_turn = (int(observation.get("turn", 0)) + 1) // 2
    return next(name for limit, name in TURN_BUCKETS[1:] if own_turn <= limit)


def decisions(
    shards: list[tuple[str, Path]],
    *,
    holdout: bool,
    fraction: float,
    per_episode: int,
    rng: random.Random,
    schema: int,
    pack_hash: str,
) -> Iterator[dict[str, Any]]:
    for run, path in shards:
        for episode in read_episodes([path]):
            if episode.get("observation_schema_version") != schema:
                raise ValueError(f"observation schema differs in {path}")
            if episode.get("pack_hash") != pack_hash:
                raise ValueError(f"card pack differs in {path}")
            if is_holdout(run, int(episode["seed"]), fraction) != holdout:
                continue
            rows = episode_decisions(episode)
            # Decisions of one game share one target; a few per game cover
            # more games for the same compute.
            if len(rows) > per_episode:
                rows = rng.sample(rows, per_episode)
            yield from rows


def shuffled(source: Iterator[dict[str, Any]], size: int, rng: random.Random):
    buffer: list[dict[str, Any]] = []
    for item in source:
        buffer.append(item)
        if len(buffer) >= size:
            yield buffer.pop(rng.randrange(len(buffer)))
    rng.shuffle(buffer)
    yield from buffer


def summarize(rows: list[dict[str, Any]], key: str) -> dict[str, Any]:
    scored = [row for row in rows if row.get(key) is not None]
    if not scored:
        return {"decisions": 0}
    targets = torch.tensor([row["target"] for row in scored])
    predictions = torch.tensor([float(row[key]) for row in scored])
    mse = float(((predictions - targets) ** 2).mean())
    variance = float(targets.var(unbiased=False))
    decided = predictions.ne(0)
    return {
        "decisions": len(scored),
        "mse": mse,
        "explained_variance": 1 - mse / variance if variance > 1e-12 else None,
        "sign_accuracy": float(
            (predictions.sign() == targets.sign())[decided].float().mean()
        )
        if decided.any()
        else None,
    }


def report(rows: list[dict[str, Any]]) -> dict[str, Any]:
    mean = sum(row["target"] for row in rows) / len(rows)
    for row in rows:
        row["constant"] = mean
    groups = defaultdict(list)
    for row in rows:
        groups[row["bucket"]].append(row)
    keys = ("constant", "online", "offline")
    return {
        "all": {key: summarize(rows, key) for key in keys},
        "by_phase": {
            name: {key: summarize(groups[name], key) for key in keys}
            for _, name in TURN_BUCKETS
            if groups.get(name)
        },
    }


@torch.no_grad()
def predict(model, tensorizer, rows, *, device, batch_size) -> None:
    model.eval()
    for start in range(0, len(rows), batch_size):
        chunk = rows[start : start + batch_size]
        batch = move_batch(
            collate([tensorizer.encode(r["decision"], r["deck"]) for r in chunk]), device
        )
        _, values = model.policy_value(batch)
        for row, value in zip(chunk, values.cpu().tolist(), strict=True):
            row["offline"] = value


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--runs", nargs="+", required=True, help="Run directories with rollouts/")
    parser.add_argument("--output", required=True)
    parser.add_argument("--data", default="data")
    parser.add_argument("--decks", default="decks/frozen_throne")
    parser.add_argument("--min-iteration", type=int, default=300,
                        help="Skip early batches, whose policy differs most from the final one")
    parser.add_argument("--max-iteration", type=int)
    parser.add_argument("--train-decisions", type=int, default=200_000)
    parser.add_argument("--holdout-decisions", type=int, default=20_000)
    parser.add_argument("--holdout-fraction", type=float, default=0.1)
    parser.add_argument("--per-episode", type=int, default=8)
    parser.add_argument("--tensor-schema", type=int, choices=(4, 5), default=5)
    parser.add_argument("--hidden-dim", type=int, default=128)
    parser.add_argument("--transformer-layers", type=int, default=2)
    parser.add_argument("--batch-size", type=int, default=128)
    parser.add_argument("--learning-rate", type=float, default=3e-4)
    parser.add_argument("--weight-decay", type=float, default=0.01)
    parser.add_argument("--eval-every", type=int, default=200, help="Optimizer steps")
    parser.add_argument("--device", default="auto")
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args()
    if not 0 < args.holdout_fraction < 1:
        parser.error("holdout fraction must be between 0 and 1")
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=False)
    torch.set_num_threads(args.threads)
    torch.manual_seed(args.seed)
    device = resolve_device(args.device)

    first = Deck.from_file(deck_paths(args.decks, "regular")[0])
    env = HearthEnv(args.data, match_config(first, first), history_limit=96)
    catalog = CardCatalog.build(env.card_catalog, env.pack_hash)
    config = model_config(
        args.tensor_schema,
        args.data,
        hidden_dim=args.hidden_dim,
        transformer_layers=args.transformer_layers,
    )
    model = HearthQNetwork(catalog, config).to(device)
    tensorizer = Tensorizer(catalog, model.config)

    shards = []
    for run in args.runs:
        directory = Path(run)
        found = sorted(
            path
            for path in (directory / "rollouts").glob("iteration-*.jsonl.gz")
            if shard_iteration(path) >= args.min_iteration
            and (args.max_iteration is None or shard_iteration(path) <= args.max_iteration)
        )
        if not found:
            raise ValueError(f"no rollout shards selected in {directory}")
        shards.extend((directory.name, path) for path in found)
    common = dict(
        fraction=args.holdout_fraction,
        per_episode=args.per_episode,
        schema=NativeEnv.observation_schema_version(),
        pack_hash=env.pack_hash,
    )

    holdout_rng = random.Random(args.seed ^ 0x40D0)
    holdout_shards = list(shards)
    holdout_rng.shuffle(holdout_shards)
    holdout = []
    for row in decisions(holdout_shards, holdout=True, rng=holdout_rng, **common):
        row["bucket"] = bucket(row["decision"])
        holdout.append(row)
        if len(holdout) >= args.holdout_decisions:
            break
    if not holdout:
        raise ValueError("no held-out decisions; widen the iteration range")

    manifest = {
        "arguments": vars(args),
        "device": device,
        "tensor_schema": tensor_schema_version(model.config),
        "parameters": parameter_count(model),
        "shards": len(shards),
        "holdout_decisions": len(holdout),
        "target": "final result of the acting student, +1 win / -1 loss / 0 draw",
        "online": "value recorded by the acting policy when the game was played",
    }
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2))

    optimizer = torch.optim.AdamW(
        model.parameters(), lr=args.learning_rate, weight_decay=args.weight_decay
    )
    train_rng = random.Random(args.seed ^ 0x7A1)
    train_shards = list(shards)
    train_rng.shuffle(train_shards)
    stream = shuffled(
        decisions(train_shards, holdout=False, rng=train_rng, **common),
        16_384,
        train_rng,
    )
    curve = output / "curve.jsonl"
    steps = seen = 0
    running = 0.0
    started = time.time()

    def evaluate() -> dict[str, Any]:
        predict(model, tensorizer, holdout, device=device, batch_size=args.batch_size)
        result = report(holdout)
        record = {
            "step": steps,
            "train_decisions": seen,
            "minutes": (time.time() - started) / 60,
            "train_mse": running / max(min(steps, args.eval_every), 1),
            **{f"holdout_{key}_mse": result["all"][key].get("mse") for key in result["all"]},
        }
        with curve.open("a") as stream_out:
            stream_out.write(json.dumps(record) + "\n")
        print(json.dumps(record), flush=True)
        return result

    result = evaluate()
    exhausted = False
    while seen < args.train_decisions and not exhausted:
        rows = []
        for row in stream:
            rows.append(row)
            if len(rows) == args.batch_size:
                break
        else:
            exhausted = True
        if not rows:
            break
        model.train()
        batch = move_batch(
            collate([tensorizer.encode(r["decision"], r["deck"]) for r in rows]), device
        )
        targets = torch.tensor([r["target"] for r in rows], device=device)
        _, values = model.policy_value(batch)
        loss = torch.nn.functional.mse_loss(values, targets)
        optimizer.zero_grad(set_to_none=True)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        optimizer.step()
        steps += 1
        seen += len(rows)
        running += loss.item()
        if steps % args.eval_every == 0:
            result = evaluate()
            running = 0.0
    if steps % args.eval_every:
        result = evaluate()
    result["train_decisions"] = seen
    result["steps"] = steps
    result["data_exhausted"] = exhausted
    (output / "result.json").write_text(json.dumps(result, indent=2))
    torch.save(
        {"model": model.state_dict(), "model_config": model.config.to_dict()},
        output / "value.pt",
    )
    print(json.dumps(result["all"], indent=2))


if __name__ == "__main__":
    main()
