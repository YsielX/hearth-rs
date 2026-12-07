"""Train the state encoder to predict what actions do, and score unseen cards.

Input is a directory written by ``transition_data``. The model is trained on
games without held-out cards and scored on three kinds of transitions it has
not trained on:

* ``seen``: new games made only of cards it has trained on;
* ``held_out/seen_play``: a trained-on card played in a game that also
  contains held-out cards;
* ``held_out/held_play``: a held-out card being played.

The gap between the first and the last is the cost of never having seen a
card. Comparing card encodings on that number does not need any RL. The
saved checkpoint is an ordinary one and can initialise PPO.
"""

from __future__ import annotations

import argparse
import gzip
import json
import math
import random
import re
import time
from pathlib import Path
from typing import Any

import torch
from torch.utils.data import DataLoader, IterableDataset, get_worker_info

from hearth_env import HearthEnv
from hearth_env._native import HearthEnv as NativeEnv

from .adaptive import deck_paths
from .catalog import CardCatalog
from .checkpoint import load_checkpoint, save_checkpoint
from .config import resolve_device
from .decks import Deck, match_config
from .model import HearthQNetwork, parameter_count
from .pretrained_vectors import apply_vectors
from .study import model_config
from .tensorize import Tensorizer, collate, move_batch, tensor_schema_version
from .transition import (
    ERROR_PARTS,
    PLAY_KINDS,
    acting_card,
    collate_targets,
    transition_errors,
    transition_loss,
    transition_pairs,
    transition_targets,
)

GROUPS = ("seen_play", "held_play", "attack", "hero_power", "other")


def group_of(decision: dict[str, Any], index: int, held: frozenset[str]) -> int:
    action = decision["actions"][index]
    kind = action["kind"]
    if kind in PLAY_KINDS:
        return int(acting_card(decision, action) in held)
    if kind == "attack":
        return 2
    return 3 if kind == "use_hero_power" else 4


def episodes(path: Path, forbidden: re.Pattern[str] | None):
    """Episodes of one shard; with ``forbidden``, only those without a match.

    Random generation effects can create a held-out card in a game whose decks
    have none. Such games are dropped whole, so nothing about a held-out card
    reaches training, not even through the event history.
    """
    with gzip.open(path, "rt", encoding="utf-8") as source:
        for line in source:
            if not line.strip():
                continue
            if forbidden is not None and forbidden.search(line):
                yield None
                continue
            yield json.loads(line)


def forbidden_pattern(held: frozenset[str]) -> re.Pattern[str] | None:
    if not held:
        return None
    return re.compile('"(?:' + "|".join(map(re.escape, sorted(held))) + ')"')


def encode(tensorizer: Tensorizer, pair, group: int) -> dict[str, Any]:
    decision, index, following, deck = pair
    return {
        "inputs": tensorizer.encode(decision, deck),
        "targets": transition_targets(tensorizer.config.max_entities, decision, following),
        "action": index,
        "group": group,
    }


def batch_of(samples: list[dict[str, Any]]) -> dict[str, Any]:
    inputs = collate([sample["inputs"] for sample in samples])
    return {
        "inputs": inputs,
        "targets": collate_targets(
            [sample["targets"] for sample in samples], inputs["entity_mask"].shape[1]
        ),
        "actions": torch.tensor([sample["action"] for sample in samples]),
        "groups": torch.tensor([sample["group"] for sample in samples]),
    }


class TrainingBatches(IterableDataset):
    """Endless shuffled batches; every loader worker reads its own shards."""

    def __init__(self, shards, tensorizer, held, *, batch_size, attack_keep, seed):
        self.shards = list(shards)
        self.tensorizer = tensorizer
        self.held = held
        self.batch_size = batch_size
        self.attack_keep = attack_keep
        self.seed = seed

    def __iter__(self):
        info = get_worker_info()
        worker, workers = (info.id, info.num_workers) if info else (0, 1)
        torch.set_num_threads(1)
        rng = random.Random(self.seed * 1009 + worker)
        shards = self.shards[worker::workers] or self.shards
        forbidden = forbidden_pattern(self.held)
        buffer: list[Any] = []
        batch: list[dict[str, Any]] = []
        while True:
            rng.shuffle(shards)
            for path in shards:
                for episode in episodes(path, forbidden):
                    if episode is None:
                        continue
                    for pair in transition_pairs(episode):
                        kind = pair[0]["actions"][pair[1]]["kind"]
                        if kind == "attack" and rng.random() >= self.attack_keep:
                            continue
                        buffer.append(pair)
                    while len(buffer) > 1024:
                        pair = buffer.pop(rng.randrange(len(buffer)))
                        batch.append(
                            encode(self.tensorizer, pair, group_of(pair[0], pair[1], self.held))
                        )
                        if len(batch) == self.batch_size:
                            yield batch_of(batch)
                            batch = []


def evaluation_set(shards, tensorizer, held, *, limit, keep, seed, batch_size):
    """A fixed sample of transitions, encoded once.

    Samples are collated as they are read: one encoded sample is padded to the
    largest state the model accepts and takes about ten times the memory it
    does inside a batch.
    """
    rng = random.Random(seed)
    batches, pending = [], []
    count = games = 0
    for path in shards:
        for episode in episodes(path, None):
            games += 1
            for pair in transition_pairs(episode):
                group = group_of(pair[0], pair[1], held)
                if rng.random() < keep[group]:
                    pending.append(encode(tensorizer, pair, group))
                    count += 1
                    if len(pending) == batch_size:
                        batches.append(batch_of(pending))
                        pending = []
            if count >= limit:
                break
        if count >= limit:
            break
    if pending:
        batches.append(batch_of(pending))
    return batches, games


@torch.no_grad()
def evaluate(model, batches, device) -> dict[str, Any]:
    model.eval()
    sums = torch.zeros(len(GROUPS), len(ERROR_PARTS))
    change = torch.zeros(len(GROUPS), len(ERROR_PARTS))
    counts = torch.zeros(len(GROUPS))
    loss_sum = torch.zeros(len(GROUPS))
    for batch in batches:
        inputs = move_batch(batch["inputs"], device)
        targets = move_batch(batch["targets"], device)
        actions = batch["actions"].to(device)
        _, _, prediction = model.evaluate(inputs, actions)
        rows = torch.arange(len(actions), device=device)
        scope = (targets, inputs["entity_mask"], inputs["action_sources"][rows, actions])
        errors = transition_errors(prediction, *scope).cpu()
        unchanged = transition_errors(None, *scope).cpu()
        for group in batch["groups"].unique().tolist():
            rows = batch["groups"].eq(group)
            sums[group] += errors[rows].sum(0)
            change[group] += unchanged[rows].sum(0)
            counts[group] += rows.sum()
            selected = {key: value[rows.to(device)] for key, value in targets.items()}
            chosen = {key: value[rows.to(device)] for key, value in prediction.items()}
            loss, _ = transition_loss(
                chosen, selected, inputs["entity_mask"][rows.to(device)]
            )
            loss_sum[group] += float(loss) * int(rows.sum())
    result = {}
    for index, name in enumerate(GROUPS):
        if not counts[index]:
            continue
        n = float(counts[index])
        # The last column repeats part of the others; it is not in the total.
        error, moved = float(sums[index, :-1].sum()) / n, float(change[index, :-1].sum()) / n
        result[name] = {
            "transitions": int(n),
            "loss": float(loss_sum[index]) / n,
            # Game units per transition: how much changed, and how much of
            # that the prediction still gets wrong.
            "change": moved,
            "error": error,
            "explained": 1 - error / moved if moved else None,
            "parts": {
                part: {
                    "change": float(change[index, i]) / n,
                    "error": float(sums[index, i]) / n,
                }
                for i, part in enumerate(ERROR_PARTS)
            },
        }
    return result


def disable_effects(model) -> None:
    """Baseline: cards keep their printed facts, but not what they do."""
    names = (
        ("card_effect_token_table", "card_effect_reference_table",
         "keyword_effect_token_table", "keyword_scripted")
        if model.config.structured_semantics
        else ("card_token_table",)
    )
    for name in names:
        getattr(model, name).zero_()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dataset", required=True, help="Directory from transition_data")
    parser.add_argument("--output", required=True)
    parser.add_argument("--data", default="data")
    parser.add_argument("--decks", default="decks/frozen_throne")
    parser.add_argument("--tensor-schema", type=int, choices=(4, 5), default=5)
    parser.add_argument("--effects", choices=("scripts", "none"), default="scripts",
                        help="none: baseline without card effects (schema 4: without text)")
    parser.add_argument("--vectors", help="File written by pretrained_vectors")
    parser.add_argument("--word-vectors", choices=("off", "add", "only"), default="off",
                        help="add: pretrained word vector plus a learned correction; "
                             "only: pretrained vector alone")
    parser.add_argument("--card-vectors", action="store_true",
                        help="Add each card's pretrained whole-script vector")
    parser.add_argument("--printed-text", action="store_true",
                        help="Schema 5: also encode the printed card text, as schema 4 does")
    parser.add_argument("--evaluate-checkpoint",
                        help="Score this checkpoint on the dataset and do not train")
    parser.add_argument("--train-transitions", type=int, default=300_000)
    parser.add_argument("--validation-shards", type=int, default=4,
                        help="Last train shards, kept for scoring on seen cards")
    parser.add_argument("--seen-evaluation", type=int, default=6_000)
    parser.add_argument("--held-out-evaluation", type=int, default=14_000)
    parser.add_argument("--attack-keep", type=float, default=0.5,
                        help="Share of attack transitions used for training")
    parser.add_argument("--hidden-dim", type=int, default=128)
    parser.add_argument("--transformer-layers", type=int, default=2)
    parser.add_argument("--batch-size", type=int, default=128)
    parser.add_argument("--learning-rate", type=float, default=3e-4)
    parser.add_argument("--weight-decay", type=float, default=0.01)
    parser.add_argument("--warmup-steps", type=int, default=200)
    parser.add_argument("--eval-every", type=int, default=400, help="Optimizer steps")
    parser.add_argument("--loader-workers", type=int, default=6)
    parser.add_argument("--device", default="auto")
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args()
    dataset = Path(args.dataset)
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=False)
    torch.set_num_threads(args.threads)
    torch.manual_seed(args.seed)
    device = resolve_device(args.device)

    first = Deck.from_file(deck_paths(args.decks, "regular")[0])
    env = HearthEnv(args.data, match_config(first, first), history_limit=96)
    catalog = CardCatalog.build(env.card_catalog, env.pack_hash)
    generated = json.loads((dataset / "manifest.json").read_text())
    if generated["pack_hash"] != env.pack_hash:
        raise ValueError("dataset was generated with a different card pack")
    if generated["observation_schema_version"] != NativeEnv.observation_schema_version():
        raise ValueError("dataset was generated with a different observation schema")
    held = frozenset(json.loads((dataset / "split.json").read_text())["held_out_cards"])

    options = {}
    if args.evaluate_checkpoint:
        model, _ = load_checkpoint(args.evaluate_checkpoint, catalog, strict_pack=True)
        if not model.config.transition_head:
            parser.error("checkpoint has no transition head")
    elif args.word_vectors != "off" or args.card_vectors:
        if not args.vectors or args.tensor_schema != 5:
            parser.error("pretrained vectors need --vectors and tensor schema 5")
        dimension = torch.load(args.vectors, weights_only=False)["word_vectors"].shape[1]
        if args.word_vectors != "off":
            options.update(
                effect_word_dim=dimension, effect_word_learned=args.word_vectors == "add"
            )
        if args.card_vectors:
            options.update(card_vector_dim=dimension)
    if args.printed_text:
        if args.tensor_schema != 5:
            parser.error("--printed-text is an option of tensor schema 5; schema 4 always reads text")
        options.update(printed_text=True)
    vectors = "effect_word_dim" in options or "card_vector_dim" in options
    if not args.evaluate_checkpoint:
        config = model_config(
            args.tensor_schema,
            args.data,
            hidden_dim=args.hidden_dim,
            transformer_layers=args.transformer_layers,
            transition_head=True,
            **options,
        )
        model = HearthQNetwork(catalog, config)
    if vectors:
        print(json.dumps({"vectors": apply_vectors(model, catalog, args.vectors)}), flush=True)
    if args.effects == "none":
        # Not stored in a checkpoint: repeat the option when scoring one.
        disable_effects(model)
    model.to(device)
    tensorizer = Tensorizer(catalog, model.config)

    train_shards = sorted((dataset / "train").glob("shard-*.jsonl.gz"))
    held_shards = sorted((dataset / "held_out").glob("shard-*.jsonl.gz"))
    if len(train_shards) <= args.validation_shards or not held_shards:
        raise ValueError("dataset has too few shards")
    validation_shards = train_shards[-args.validation_shards :]
    train_shards = train_shards[: -args.validation_shards]

    started = time.time()
    seen_batches, seen_games = evaluation_set(
        validation_shards, tensorizer, held, limit=args.seen_evaluation,
        keep=(0.5, 1.0, 0.15, 0.15, 0.5), seed=args.seed ^ 0x5EE, batch_size=256,
    )
    held_batches, held_games = evaluation_set(
        held_shards, tensorizer, held, limit=args.held_out_evaluation,
        keep=(0.3, 1.0, 0.1, 0.1, 0.3), seed=args.seed ^ 0x4E1D, batch_size=256,
    )
    manifest = {
        "arguments": vars(args),
        "device": device,
        "tensor_schema": tensor_schema_version(model.config),
        "parameters": parameter_count(model),
        "held_out_cards": len(held),
        "train_shards": len(train_shards),
        "evaluation": {
            "seen": {"games": seen_games, "batches": len(seen_batches)},
            "held_out": {"games": held_games, "batches": len(held_batches)},
        },
        "evaluation_minutes": (time.time() - started) / 60,
    }
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2))
    print(json.dumps(manifest["evaluation"]), flush=True)
    if args.evaluate_checkpoint:
        result = {
            "seen": evaluate(model, seen_batches, device),
            "held_out": evaluate(model, held_batches, device),
        }
        (output / "result.json").write_text(json.dumps(result, indent=2))
        return

    steps_total = math.ceil(args.train_transitions / args.batch_size)
    optimizer = torch.optim.AdamW(
        model.parameters(), lr=args.learning_rate, weight_decay=args.weight_decay
    )

    def rate(step: int) -> float:
        if step < args.warmup_steps:
            return (step + 1) / args.warmup_steps
        progress = (step - args.warmup_steps) / max(steps_total - args.warmup_steps, 1)
        return 0.1 + 0.9 * 0.5 * (1 + math.cos(math.pi * min(progress, 1.0)))

    scheduler = torch.optim.lr_scheduler.LambdaLR(optimizer, rate)
    loader = DataLoader(
        TrainingBatches(
            train_shards, tensorizer, held, batch_size=args.batch_size,
            attack_keep=args.attack_keep, seed=args.seed,
        ),
        batch_size=None,
        num_workers=args.loader_workers,
        prefetch_factor=4 if args.loader_workers else None,
    )
    curve = output / "curve.jsonl"
    running: dict[str, float] = {}
    since = 0
    started = time.time()

    def report(step: int) -> dict[str, Any]:
        result = {
            "seen": evaluate(model, seen_batches, device),
            "held_out": evaluate(model, held_batches, device),
        }
        record = {
            "step": step,
            "train_transitions": step * args.batch_size,
            "minutes": (time.time() - started) / 60,
            "train": {key: value / max(since, 1) for key, value in running.items()},
            "seen_play_error": result["seen"]["seen_play"]["error"],
            "held_out_seen_play_error": result["held_out"]["seen_play"]["error"],
            "held_out_held_play_error": result["held_out"]["held_play"]["error"],
            "held_out_held_play_change": result["held_out"]["held_play"]["change"],
            "effect": {
                f"{split}/{group}": [
                    round(result[split][group]["parts"]["effect"][key], 4)
                    for key in ("error", "change")
                ]
                for split, group in (
                    ("seen", "seen_play"),
                    ("held_out", "seen_play"),
                    ("held_out", "held_play"),
                )
            },
        }
        with curve.open("a") as stream:
            stream.write(json.dumps(record) + "\n")
        print(json.dumps(record), flush=True)
        return result

    result = report(0)
    step = 0
    for batch in loader:
        model.train()
        inputs = move_batch(batch["inputs"], device)
        targets = move_batch(batch["targets"], device)
        _, _, prediction = model.evaluate(inputs, batch["actions"].to(device))
        loss, parts = transition_loss(prediction, targets, inputs["entity_mask"])
        optimizer.zero_grad(set_to_none=True)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        optimizer.step()
        scheduler.step()
        step += 1
        since += 1
        for key, value in {"loss": float(loss.detach()), **parts}.items():
            running[key] = running.get(key, 0.0) + value
        if step % args.eval_every == 0 or step == steps_total:
            result = report(step)
            running, since = {}, 0
        if step == steps_total:
            break
    result["steps"] = step
    result["train_transitions"] = step * args.batch_size
    (output / "result.json").write_text(json.dumps(result, indent=2))
    save_checkpoint(
        output / "model.pt", model, catalog, step=step, phase="transition_pretrain",
        metrics={
            "seen_play_error": result["seen"]["seen_play"]["error"],
            "held_play_error": result["held_out"]["held_play"]["error"],
        },
    )
    summary = {
        split: {
            name: {k: round(v, 3) for k, v in group.items() if k in ("change", "error", "explained")}
            for name, group in groups.items()
        }
        for split, groups in result.items()
        if isinstance(groups, dict)
    }
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
