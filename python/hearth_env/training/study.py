"""Larger paired training study with bounded expert reuse and reserved audit calls."""

from __future__ import annotations

import argparse
import copy
import fcntl
import hashlib
import json
import random
import shutil
import signal
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from dataclasses import asdict, replace
from pathlib import Path

import torch

from hearth_env import HearthEnv

from . import tactics
from .adaptive import deck_paths, emit, evaluate, label_metrics
from .catalog import CardCatalog
from .checkpoint import load_checkpoint, save_checkpoint
from .config import ModelConfig, TrainConfig, resolve_device
from .decks import Deck, DeckPool, match_config
from .expert_replay import ExpertReplay
from .learn import train_batch
from .lua_effects import keyword_effects
from .manifests import archetype_labels, load_split_paths, write_deck_split
from .model import HearthQNetwork
from .hidden import with_hidden_cards
from .lookahead import lookahead_label
from .league import CheckpointLeague
from .pooled import TrainingPool
from .ppo import build_ppo_experiences, train_ppo_epochs
from .rollout import ParallelCollector, RolloutJob
from .sequence_train import train_sequences
from .semantics import KEYWORDS
from .teacher import TeacherQueue
from .tensorize import Tensorizer
from .trajectory import (
    BackgroundWriter,
    TrainingSample,
    has_excluded_cards,
    write_episodes,
)

HOLDOUT = ("CS2_172", "CS2_182", "CS2_200")


def model_config(tensor_schema, data, **options):
    """Configuration of a newly initialized no-concede student."""
    if tensor_schema not in {4, 5}:
        raise ValueError("study models use tensor schema 4 or 5")
    if tensor_schema == 5:
        options.update(
            structured_semantics=True,
            keyword_effects=keyword_effects(data, KEYWORDS),
        )
    return ModelConfig(allow_concede=False, extended_semantics=True, **options)


def initial_model(
    catalog, checkpoint=None, tensor_schema=4, data="data", accept_pack_change=False, **options
):
    if checkpoint is None:
        return HearthQNetwork(catalog, model_config(tensor_schema, data, **options)), None
    path = Path(checkpoint).resolve()
    # The same cards, but the weights may come from an earlier engine build.
    model, payload = load_checkpoint(
        path, catalog, strict_pack=not accept_pack_change, strict_engine=False
    )
    if set(payload["catalog"]["card_ids"]) != set(catalog.id_to_index):
        # A script may have been corrected since; the list of cards may not differ.
        raise ValueError("the checkpoint was made for a different list of cards")
    if model.config.allow_concede or not model.config.extended_semantics:
        raise ValueError("study initialization requires no-concede extended semantics")
    if options.get("hidden_cards"):
        model = with_hidden_cards(model, catalog)
    return model, {
        "path": str(path),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "engine_build": payload.get("engine_build"),
        "pack_hash": payload["catalog"]["pack_hash"],
    }


def scheduled_matches(decks, count, seed, archetypes=None):
    """Class-stratified and independent of all learner/teacher random state.

    A class draws one of its decks. With ``archetypes``, a label per deck
    (``manifests.archetype_labels``), it draws one of its archetypes first and
    a deck of that archetype second, so a list that dozens of players brought
    to a tournament counts once and not dozens of times.
    """
    grouped = defaultdict(lambda: defaultdict(list))
    for index, deck in enumerate(decks):
        label = archetypes[index] if archetypes is not None else None
        grouped[deck.card_class][label].append(deck)
    classes = sorted(grouped)
    rng = random.Random(seed)
    offset, opponent_offset = rng.randrange(len(classes)), rng.randrange(len(classes))

    def pick(card_class):
        groups = list(grouped[card_class].values())
        # Without labels a class is one group: one draw, as it always was.
        members = rng.choice(groups) if archetypes is not None else groups[0]
        return rng.choice(members)

    return [
        match_config(
            pick(classes[(i + offset) % len(classes)]),
            pick(classes[(i // len(classes) + i + opponent_offset) % len(classes)]),
        )
        for i in range(count)
    ]


def opponent_spec(rng, mine, *, self_play, league, past):
    """The other seat of a training game, given the trained seat's spec.

    With probability ``self_play`` the same model as it is now, trained on as
    well; with probability ``league`` one of the earlier versions in ``past``;
    otherwise, and while there is no earlier version, the heuristic bot.
    """
    if self_play + league <= 0:
        return {"kind": "heuristic"}
    draw = rng.random()
    if draw < self_play:
        return dict(mine)
    if draw < self_play + league and past:
        return {"kind": "model", "checkpoint": str(rng.choice(past)), "sample": True}
    return {"kind": "heuristic"}


def opponent_kind(policies):
    """Whom the trained seat of a game met: itself, the league or the bot."""
    if all(spec.get("train") for spec in policies):
        return "self"
    other = next(spec for spec in policies if not spec.get("train"))
    return "league" if other.get("kind") == "model" else other.get("kind", "heuristic")


def prepare_splits(args, directory, catalog):
    path = directory / "splits" / "deck_split_manifest.json"
    if not path.exists():
        if args.full_pool:
            paths = sorted(Path(args.decks).glob("*.json"))
        else:
            paths = [
                p
                for p in deck_paths(args.decks, "regular")
                if not set(Deck.from_file(p).cards).intersection(HOLDOUT)
            ]
        prior = frozenset(
            row["fingerprint"]
            for manifest in args.prior_split
            for row in json.loads(Path(manifest).read_text())["splits"]["train"]
        )
        write_deck_split(paths, path.parent, catalog, seed=args.seed, prior_train=prior)
    decks = {
        split: [Deck.from_file(p) for p in load_split_paths(path, split)]
        for split in ("train", "validation", "test")
    }
    return decks


def add_holdouts(decks, catalog):
    changed = []
    for i, deck in enumerate(decks):
        card = HOLDOUT[i % len(HOLDOUT)]
        cost = catalog.entries[card]["definition"]["cost"]
        candidates = [
            (abs(catalog.entries[c]["definition"].get("cost", 0) - cost), j)
            for j, c in enumerate(deck.cards)
            if c not in deck.protected_cards
            and catalog.entries[c]["definition"].get("kind") == "minion"
        ]
        if len(candidates) < 2:
            continue
        cards = list(deck.cards)
        for _, index in sorted(candidates)[:2]:
            cards[index] = card
        changed.append(replace(deck, cards=tuple(cards), name=deck.name + " heldout"))
    return changed


# A deck needs this many held-out card copies to count as a held-out deck.
HELD_OUT_DECK_COPIES = 3


def without_held_out(deck, held, pool):
    """The deck with every held-out card replaced by a similar trained-on card.

    Replacements are class-legal cards of the same kind and nearly the same
    cost, chosen reproducibly per deck, so the deck keeps its curve and shape.
    """
    if not held.intersection(deck.cards):
        return deck
    definitions = pool.catalog.entries
    rng = random.Random(f"held-out:{deck.name}")
    cards = list(deck.cards)
    counts = Counter(cards)
    highlander = len(counts) == len(cards)
    candidates = [c for c in pool._pools[deck.card_class] if c not in held]
    for index, card in enumerate(cards):
        if card not in held:
            continue
        original = definitions[card]["definition"]
        counts[card] -= 1

        def fits(candidate, spread, same_kind):
            definition = definitions[candidate]["definition"]
            limit = 1 if highlander or definition.get("rarity") == "legendary" else 2
            return (
                counts[candidate] < limit
                and (not same_kind or definition.get("kind") == original.get("kind"))
                and abs(definition.get("cost", 0) - original.get("cost", 0)) <= spread
                and pool._runes_fit(cards[:index] + [candidate] + cards[index + 1 :])
            )

        # A hero card may be the only one of its kind in the class: then any
        # card of a similar cost takes its slot.
        for spread, same_kind in ((1, True), (2, True), (1, False), (100, False)):
            options = [c for c in candidates if fits(c, spread, same_kind)]
            if options:
                break
        else:
            raise ValueError(f"no trained-on replacement for {card} in {deck.name}")
        cards[index] = rng.choice(options)
        counts[cards[index]] += 1
    return replace(deck, cards=tuple(cards), adapted=True)


def apply_card_split(decks, held, catalog):
    """Training and evaluation decks for a study that sets cards aside.

    Returns the decks without held-out cards, the original decks that contain
    several of them, and those same decks with the held-out cards replaced.
    The last two differ only in the held-out cards.
    """
    everything = [deck for split in decks.values() for deck in split]
    pool = DeckPool(
        catalog, everything, curated_probability=1.0, perturb_probability=0.0
    )
    cleaned = {
        split: [without_held_out(deck, held, pool) for deck in members]
        for split, members in decks.items()
    }
    pairs = [
        (deck, clean)
        for deck, clean in zip(decks["train"], cleaned["train"], strict=True)
        if sum(card in held for card in deck.cards) >= HELD_OUT_DECK_COPIES
    ]
    if not pairs:
        raise ValueError("no training deck contains enough held-out cards")
    return cleaned, [deck for deck, _ in pairs], [clean for _, clean in pairs]


def queues_for(args, directory):
    if not args.teacher_budget:
        return {}
    audit = args.teacher_budget * 3 // 10
    validation = min(100, args.teacher_budget // 10)
    budgets = {
        "adaptive": args.teacher_budget - audit - validation,
        "audit": audit,
        "validation": validation,
    }
    return {
        name: TeacherQueue(
            directory / "teacher" / name,
            model=args.teacher_model,
            effort=args.teacher_effort,
            budget=budget,
            workers=max(1, args.teacher_workers - 2) if name == "adaptive" else 1,
            timeout=180,
            max_pending=args.teacher_pending,
        )
        for name, budget in budgets.items()
        if budget
    }


def refresh_queues(queues, iteration, target_iterations):
    fraction = 0.25 + 0.75 * min((iteration + 1) / max(target_iterations, 1), 1)
    for name, queue in queues.items():
        if name == "validation":
            queue.release(queue.budget)
        else:
            queue.release(int(queue.budget * fraction))
            queue.retire_before(iteration - 20)


def teacher_summary(queues):
    rows = {name: q.summary() for name, q in queues.items()}
    return {"calls": sum(r["calls"] for r in rows.values()), "queues": rows}


def training_labels(queues):
    return [
        item
        for name, q in queues.items()
        if name != "validation"
        for item in q.samples()
    ]


def submit_candidates(
    episode, queue, actor, split, coverage, rng, *, actor_iteration=0
):
    if split == "validation":
        # Reference observations must not change training novelty or its RNG.
        coverage = {}
        rng = random.Random(episode["seed"])
    candidates = [s for s in episode["steps"] if "teacher_request" in s]
    rng.shuffle(candidates)
    accepted = 0
    for item in candidates:
        observation = item["decision"]["observation"]
        visible = sorted(e.get("card_id") or "" for e in observation["entities"])
        signature = json.dumps([observation["self_player"]["class"], visible])
        novelty = 1 / (1 + coverage.get(signature, 0)) ** 0.5
        sample = {
            "decision": item["decision"],
            "self_deck": episode["match_config"]["decks"][
                item["decision"]["actor_seat"]
            ],
            "split": split,
            "parent_seed": episode["seed"],
            "actor_checkpoint": str(actor),
            "actor_iteration": actor_iteration,
            "student_action": item["action_index"],
            "query": {**item["query"], "novelty": novelty},
        }
        key, status = queue.submit(
            item.pop("teacher_request"),
            sample,
            priority=0
            if item["query"]["reason"] == "uniform_audit"
            else 0.7 * item["query"]["entropy"] + 0.3 * novelty,
        )
        item["teacher"] = {"key": key, "status": status}
        if status == "submitted":
            coverage[signature] = coverage.get(signature, 0) + 1
            accepted += 1
    return accepted


def prune_validation_coverage(coverage, path, before_seed):
    """Migrate the early v2 checkpoint's shared novelty bookkeeping."""
    if not path.exists():
        return
    db = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)
    try:
        rows = db.execute("SELECT sample FROM requests").fetchall()
    finally:
        db.close()
    for (raw,) in rows:
        sample = json.loads(raw)
        if sample["parent_seed"] >= before_seed:
            continue
        observation = sample["decision"]["observation"]
        signature = json.dumps(
            [
                observation["self_player"]["class"],
                sorted(e.get("card_id") or "" for e in observation["entities"]),
            ]
        )
        if signature in coverage:
            coverage[signature] -= 1
            if coverage[signature] <= 0:
                del coverage[signature]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--data", default="data")
    parser.add_argument("--decks", default="decks/frozen_throne")
    parser.add_argument("--combo-eval", action="store_true",
                        help="Also report the plain model on the fixed development puzzles")
    parser.add_argument("--full-pool", action="store_true",
                        help="Include combo lists and keep all original and generated cards")
    parser.add_argument("--prior-split", nargs="+", default=[],
                        help="Keep earlier training lists and their clusters in train")
    parser.add_argument("--sequence-roots", type=int, default=0,
                        help="Training games to search after each PPO iteration")
    parser.add_argument("--sequence-width", type=int, default=6)
    parser.add_argument("--sequence-depth", type=int, default=6)
    parser.add_argument("--sequence-budget", type=int, default=256)
    parser.add_argument("--sequence-samples", type=int, default=2)
    parser.add_argument(
        "--deck-sampling",
        choices=("deck", "archetype"),
        help="How a class draws its deck for a training or evaluation game: "
             "any of its decks alike, or one of its archetypes (near-duplicate "
             "lists) first and a deck of it second. New runs default to "
             "archetype; a resumed run keeps what it was started with",
    )
    parser.add_argument("--seed", type=int, default=20260908)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--initial-checkpoint", help="Initialize a new study from frozen model weights; optimizer and PPO counters start fresh")
    parser.add_argument(
        "--accept-pack-change",
        action="store_true",
        help="Let --initial-checkpoint and --card-split come from a card pack whose "
             "scripts have changed since; the list of cards must still be the same",
    )
    parser.add_argument(
        "--max-failures",
        type=int,
        default=0,
        help="Games that end in an engine error before the run stops. Each is "
             "saved under failures/ and left out of training",
    )
    parser.add_argument("--iterations", type=int, default=1000)
    parser.add_argument("--episodes", type=int, default=32)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--threads", type=int, default=2)
    parser.add_argument("--batch-size", type=int, default=32)
    parser.add_argument(
        "--device",
        default="cpu",
        help="Learner device (cpu, cuda, auto); rollout actors always use CPU",
    )
    parser.add_argument("--ppo-epochs", type=int, default=1)
    parser.add_argument("--learning-rate", type=float, default=3e-5)
    parser.add_argument(
        "--tensor-schema",
        type=int,
        choices=(4, 5),
        default=5,
        help="Schema of a newly initialized student; a resumed or --initial-checkpoint model keeps its own",
    )
    parser.add_argument(
        "--transition-coefficient",
        type=float,
        default=0.0,
        help="Weight of the next-state prediction loss on the student's own decisions; "
             "a new student then gets a transition head, an --initial-checkpoint must have one",
    )
    parser.add_argument(
        "--hidden-coefficient",
        type=float,
        default=0.0,
        help="Weight of the loss for guessing the opponent's face-down cards "
             "(see hidden.py). The student is then given those cards as tokens "
             "and a head that guesses them; an --initial-checkpoint without them "
             "is extended and starts out playing exactly as before",
    )
    parser.add_argument(
        "--card-split",
        help="split.json from transition_data: its held-out cards are replaced in "
             "every training deck and evaluated in the decks that originally had them",
    )
    parser.add_argument("--teacher-budget", type=int, default=1000)
    parser.add_argument("--teacher-workers", type=int, default=4)
    parser.add_argument("--teacher-pending", type=int, default=64,
                        help="Requests one teacher queue may hold unanswered; with the "
                             "workers it bounds the teacher calls per iteration")
    parser.add_argument("--teacher-model", default="gpt-5.6-terra",
                        help="Codex model that labels expert decisions")
    parser.add_argument("--teacher-effort", default="medium",
                        help="Reasoning effort of the teacher model")
    parser.add_argument(
        "--lookahead-labels",
        type=float,
        default=0.0,
        help="Share of the student's training decisions that are also played out "
             "in forks of the game (see lookahead.py); the action the engine shows "
             "to be best becomes an expert label, like a teacher's answer",
    )
    parser.add_argument(
        "--lookahead-follow",
        action="store_true",
        help="Also play those decisions the way the engine showed, so the value "
             "head learns from the games of the model that looks ahead",
    )
    parser.add_argument(
        "--lookahead-samples",
        type=int,
        default=1,
        help="Forks, each with its own deal of the unread cards, per candidate",
    )
    parser.add_argument(
        "--lookahead-reply-from-hand",
        action="store_true",
        help="Let the opponent of each fork play the hand it was dealt there",
    )
    parser.add_argument(
        "--lookahead-guess",
        action="store_true",
        help="Deal each fork the opponent's hand and Secrets sampled from the "
             "student's own guess instead of at random; needs --hidden-coefficient",
    )
    parser.add_argument("--max-label-uses", type=int, default=32)
    parser.add_argument("--bc-coefficient", type=float, default=0.5)
    parser.add_argument("--bc-updates", type=int, default=2)
    parser.add_argument("--eval-groups", type=int, default=72)
    parser.add_argument("--eval-every", type=int, default=100)
    parser.add_argument(
        "--pool-training",
        action="store_true",
        help="The processes that play the games also compute the gradients, each "
             "for the games it played, and the games stay with them. For runs "
             "without a teacher and without lookahead labels, on the CPU",
    )
    parser.add_argument(
        "--self-play",
        type=float,
        default=0.0,
        help="Share of training games the model plays against itself as it is "
             "now; both seats are then learnt from",
    )
    parser.add_argument(
        "--league",
        type=float,
        default=0.0,
        help="Share of training games against an earlier version of the model "
             "from the run's league directory; the rest are against the bot",
    )
    parser.add_argument(
        "--league-every",
        type=int,
        default=25,
        help="Iterations between adding the current model to the league",
    )
    parser.add_argument(
        "--league-seed",
        nargs="*",
        default=[],
        help="Checkpoints a new run's league starts with, oldest first",
    )
    parser.add_argument(
        "--league-opponents",
        type=int,
        default=3,
        help="Earlier versions drawn for one iteration's league games",
    )
    parser.add_argument(
        "--reference-checkpoint",
        help="A fixed model the evaluation also plays against, on the seen and "
             "unseen panels",
    )
    parser.add_argument(
        "--keep-rollouts",
        type=int,
        help="Games per iteration whose record is written; all of them by default",
    )
    parser.add_argument("--max-minutes", type=float, default=480)
    args = parser.parse_args()
    for name in (
        "iterations",
        "episodes",
        "workers",
        "threads",
        "batch_size",
        "ppo_epochs",
        "teacher_workers",
        "teacher_pending",
        "max_label_uses",
        "eval_groups",
        "eval_every",
        "sequence_width",
        "sequence_depth",
        "sequence_budget",
        "sequence_samples",
    ):
        if getattr(args, name) < 1:
            parser.error(f"{name} must be positive")
    if args.full_pool and args.card_split:
        parser.error("--full-pool is incompatible with --card-split")
    if not 0 <= args.sequence_roots <= args.episodes:
        parser.error("--sequence-roots must be between zero and --episodes")
    if args.sequence_roots and not args.full_pool:
        parser.error("search can expose generated cards and requires --full-pool")
    if args.transition_coefficient < 0 or args.hidden_coefficient < 0:
        parser.error("budgets and coefficients cannot be negative")
    if args.lookahead_guess and not args.hidden_coefficient:
        parser.error("lookahead-guess needs hidden-coefficient")
    if args.lookahead_samples < 1:
        parser.error("lookahead-samples must be positive")
    if args.teacher_budget < 0 or args.bc_updates < 0 or args.bc_coefficient < 0:
        parser.error("budgets and coefficients cannot be negative")
    if not 0 <= args.lookahead_labels <= 1:
        parser.error("lookahead-labels is a share between 0 and 1")
    if args.lookahead_follow and not args.lookahead_labels:
        parser.error("lookahead-follow needs lookahead-labels")
    if args.learning_rate <= 0:
        parser.error("learning rate must be positive")
    directory = Path(args.run_dir).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "run.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run(args, directory)


def run(args, directory):
    torch.set_num_threads(args.threads)
    torch.manual_seed(args.seed)
    rng = random.Random(args.seed ^ 0x11EA)
    query_rng = random.Random(args.seed ^ 0x77EA)
    first = Deck.from_file(min(Path(args.decks).glob("*.json")))
    env = HearthEnv(args.data, match_config(first, first), history_limit=96)
    catalog = CardCatalog.build(env.card_catalog, env.pack_hash)
    if args.combo_eval:
        puzzles = tactics.cases(tactics.FIXTURES / "combos.jsonl")
        tactics.verify(HearthEnv(args.data, puzzles[0]["match_config"], history_limit=96), puzzles)
    holdout = () if args.full_pool else HOLDOUT
    decks = prepare_splits(args, directory, catalog)
    held_out_decks = None
    if args.card_split:
        split = json.loads(Path(args.card_split).read_text())
        if split["pack_hash"] != env.pack_hash:
            unknown = set(split["held_out_cards"]) - set(catalog.id_to_index)
            if not args.accept_pack_change or unknown:
                raise ValueError("card split was made for a different card pack")
        # The three vanilla minions stay excluded; decks with them are not in
        # any split, and they test statistics only, not effects.
        holdout = tuple(sorted({*HOLDOUT, *split["held_out_cards"]}))
        decks, *held_out_decks = apply_card_split(decks, frozenset(holdout), catalog)
    excluded = frozenset(holdout)
    latest = directory / "latest.pt"
    if latest.exists() != args.resume:
        raise ValueError("use --resume for an existing model or a new directory")
    config = TrainConfig(
        seed=args.seed,
        device=args.device,
        amp=False,
        batch_size=args.batch_size,
        ppo_epochs=args.ppo_epochs,
        ppo_learning_rate=args.learning_rate,
        weight_decay=0.01,
        ppo_bc_coefficient=args.bc_coefficient,
        transition_coefficient=args.transition_coefficient,
        hidden_coefficient=args.hidden_coefficient,
        excluded_cards=holdout,
    )
    payload = {}
    if args.resume:
        old = json.loads((directory / "manifest.json").read_text())
        # Runs created before this option existed drew any deck of the class.
        saved_sampling = old["arguments"].get("deck_sampling") or "deck"
        if args.deck_sampling not in (None, saved_sampling):
            raise ValueError("resume changes frozen configuration: deck_sampling")
        args.deck_sampling = saved_sampling
        for key in (
            "seed",
            "data",
            "decks",
            "episodes",
            "batch_size",
            "max_label_uses",
            "bc_coefficient",
            "bc_updates",
            "eval_groups",
        ):
            if old["arguments"][key] != vars(args)[key]:
                raise ValueError(f"resume changes frozen configuration: {key}")
        # Runs created before these options existed used the fixed values.
        for key, original in (
            ("ppo_epochs", 1),
            ("learning_rate", 3e-5),
            ("transition_coefficient", 0.0),
            ("card_split", None),
            ("full_pool", False),
            ("combo_eval", False),
            ("prior_split", []),
            ("sequence_roots", 0),
            ("sequence_width", 6),
            ("sequence_depth", 6),
            ("sequence_budget", 256),
            ("sequence_samples", 2),
            ("teacher_model", "gpt-5.6-terra"),
            ("teacher_effort", "medium"),
            ("lookahead_labels", 0.0),
            ("lookahead_follow", False),
            ("hidden_coefficient", 0.0),
            ("lookahead_samples", 1),
            ("lookahead_reply_from_hand", False),
            ("lookahead_guess", False),
        ):
            if old["arguments"].get(key, original) != vars(args)[key]:
                raise ValueError(f"resume changes frozen configuration: {key}")
        if args.initial_checkpoint is not None:
            source = old.get("initialization")
            if not source or str(Path(args.initial_checkpoint).resolve()) != source["path"]:
                raise ValueError("resume changes initialization provenance")
        model, payload = load_checkpoint(latest, catalog, strict_pack=True)
    else:
        args.deck_sampling = args.deck_sampling or "archetype"
        model, initialization = initial_model(
            catalog,
            args.initial_checkpoint,
            args.tensor_schema,
            args.data,
            transition_head=args.transition_coefficient > 0,
            hidden_cards=args.hidden_coefficient > 0,
            accept_pack_change=args.accept_pack_change,
        )
        if args.sequence_roots:
            model.enable_sequence_head()
        save_checkpoint(directory / "initial.pt", model, catalog, phase="initial")
        if args.league_seed:
            (directory / "league").mkdir(exist_ok=True)
        for number, path in enumerate(args.league_seed):
            # Named to sort, oldest first, before the versions this run adds.
            shutil.copyfile(path, directory / "league" / f"snapshot-000000-{number}.pt")
        manifest = {
            "version": 2,
            "initialization": initialization,
            "arguments": vars(args),
            "train_config": config.to_dict(),
            "engine_build": env.engine_build,
            "pack_hash": env.pack_hash,
            "holdout_cards": holdout,
            "held_out_decks": len(held_out_decks[0]) if held_out_decks else None,
            "classes": {
                s: dict(Counter(d.card_class for d in ds)) for s, ds in decks.items()
            },
            "eval_seed": args.seed + 10**12,
            "test_seed": args.seed + 4 * 10**12,
            "query_reservations": "600 adaptive / 300 audit / 100 validation at budget 1000; 25% frontloaded, remainder paced across training",
        }
        (directory / "manifest.json").write_text(json.dumps(manifest, indent=2))
    if args.transition_coefficient > 0 and not model.config.transition_head:
        raise ValueError(
            "--transition-coefficient needs a model with a transition head; "
            "initialise from a transition_fit checkpoint or start a new student"
        )
    by_archetype = args.deck_sampling == "archetype"
    train_archetypes = archetype_labels(decks["train"]) if by_archetype else None
    held_out_archetypes = (
        archetype_labels(held_out_decks[0]) if by_archetype and held_out_decks else None
    )
    tensorizer = Tensorizer(catalog, model.config)
    # Actors always run on CPU. The learner may use an accelerator; behaviour
    # probabilities are then re-verified on a CPU copy, the arithmetic the
    # actors used, before the accelerator computes any gradient.
    device = resolve_device(args.device)
    model.to(device)
    optimizer = torch.optim.AdamW(
        model.parameters(),
        lr=config.ppo_learning_rate,
        weight_decay=config.weight_decay,
    )
    if args.resume:
        optimizer.load_state_dict(payload["optimizer"])
        rng.setstate(payload["rng"])
        query_rng.setstate(payload["query_rng"])
        torch.set_rng_state(payload["torch_rng"])
    iteration, steps = payload.get("iteration", 0), payload.get("step", 0)
    replay = ExpertReplay(
        max_uses=args.max_label_uses, seed=args.seed, state=payload.get("expert_replay")
    )
    coverage = payload.get("coverage", {})
    if args.resume and payload.get("controller_version", 2) < 3:
        prune_validation_coverage(
            coverage,
            directory / "teacher/validation/requests.sqlite3",
            args.seed + 2 * 10**12 + iteration,
        )
    metrics_path = directory / "metrics.jsonl"
    matches_path = directory / "evaluation_matches.json"
    if not matches_path.exists():
        matches_path.write_text(
            json.dumps(
                {
                    "seen": scheduled_matches(
                        decks["train"], args.eval_groups, args.seed + 1, train_archetypes
                    ),
                    "unseen": scheduled_matches(
                        decks["validation"],
                        args.eval_groups,
                        args.seed + 2,
                        archetype_labels(decks["validation"]) if by_archetype else None,
                    ),
                    **({} if args.full_pool else
                        {
                            # Same decks and pairings; only the held-out
                            # cards differ between the two panels.
                            # One set of labels for both, or the pairings
                            # would differ where the replaced cards change
                            # which lists count as near-duplicates.
                            "heldout_cards": scheduled_matches(
                                held_out_decks[0],
                                args.eval_groups,
                                args.seed + 3,
                                held_out_archetypes,
                            ),
                            "heldout_replaced": scheduled_matches(
                                held_out_decks[1],
                                args.eval_groups,
                                args.seed + 3,
                                held_out_archetypes,
                            ),
                        }
                        if held_out_decks
                        else {
                            "heldout_cards": scheduled_matches(
                                add_holdouts(decks["train"], catalog),
                                args.eval_groups,
                                args.seed + 3,
                            )
                        }
                    ),
                }
            )
        )
    matches = json.loads(matches_path.read_text())
    queues = queues_for(args, directory)
    collector = ParallelCollector(
        args.data,
        env.match_config,
        workers=args.workers,
        history_limit=96,
        failure_dir=directory / "failures",
        max_failures=args.max_failures,
    )
    writer = BackgroundWriter()
    pool = None
    if args.pool_training:
        if queues or args.lookahead_labels or device != "cpu":
            raise ValueError(
                "--pool-training is for runs on the CPU with no teacher budget "
                "and no lookahead labels"
            )
        # Only the shape of the model is read from this file.
        save_checkpoint(directory / "actor.pt", model, catalog, step=steps, phase="actor")
        pool = TrainingPool(
            args.data,
            env.match_config,
            model,
            config,
            directory / "actor.pt",
            workers=args.workers,
            history_limit=96,
            failure_dir=directory / "failures",
            max_failures=args.max_failures,
        )
    started = time.monotonic()
    stopping = threading.Event()
    previous_handlers = {
        sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)
    }
    for sig in previous_handlers:
        signal.signal(sig, lambda *_: stopping.set())

    def checkpoint():
        save_checkpoint(
            latest,
            model,
            catalog,
            optimizer=optimizer,
            step=steps,
            phase="study",
            extra_state={
                "iteration": iteration,
                "rng": rng.getstate(),
                "query_rng": query_rng.getstate(),
                "torch_rng": torch.get_rng_state(),
                "expert_replay": replay.state(),
                "coverage": coverage,
                "controller_version": 4,
                "engine_migrations": payload.get("engine_migrations", []),
            },
        )

    def assess(phase):
        result = {
            "event": phase,
            "iteration": iteration,
            "engine_build": env.engine_build,
            "teacher": teacher_summary(queues),
            "expert_replay": replay.summary(),
            "evaluations": {
                name: evaluate(
                    collector, env, latest, ms, args.seed + 10**12 + n * 10**6
                )
                for n, (name, ms) in enumerate(matches.items())
            },
        }
        if args.combo_eval:
            result["combo_eval"] = tactics.plain_score(collector, latest, puzzles)
        if args.reference_checkpoint:
            # Winning more against the bot is not the only way to get better.
            for n, name in enumerate(("seen", "unseen")):
                result["evaluations"][f"reference_{name}"] = evaluate(
                    collector,
                    env,
                    latest,
                    matches[name],
                    args.seed + 10**12 + (20 + n) * 10**6,
                    opponent={
                        "kind": "model",
                        "checkpoint": args.reference_checkpoint,
                        "sample": False,
                    },
                )
        if "validation" in queues:
            samples = [s for _, s in queues["validation"].samples("validation")]
            result["validation_labels"] = label_metrics(model, tensorizer, samples)
        (directory / f"evaluation-{iteration:06d}.json").write_text(
            json.dumps(result, indent=2)
        )
        emit(metrics_path, result)
        save_checkpoint(
            directory / "snapshots" / f"step-{iteration:06d}.pt",
            model,
            catalog,
            step=steps,
            phase="study_snapshot",
            extra_state={"engine_migrations": payload.get("engine_migrations", [])},
        )
        return result

    try:
        refresh_queues(queues, iteration, args.iterations)
        if payload.get("controller_version", 0) < 4:
            emit(
                metrics_path,
                {
                    "event": "controller_update",
                    "controller_version": 4,
                    "iteration": iteration,
                    "teacher": teacher_summary(queues),
                    "expert_replay": replay.summary(),
                    "changes": [
                        "training query budget paced over full horizon",
                        "600/300/100 query allocation at budget 1000",
                        "unstarted requests older than 20 actor versions can expire",
                        "sparse joint BC weighted by actual sample fraction",
                        "standalone BC requires a full distinct minibatch",
                    ],
                },
            )
        for queue in queues.values():
            queue.start()
        if not args.resume:
            checkpoint()
            assess("baseline")
        while (
            iteration < args.iterations
            and time.monotonic() - started < args.max_minutes * 60
            and not stopping.is_set()
            and not (directory / "STOP").exists()
        ):
            refresh_queues(queues, iteration, args.iterations)
            actor = directory / "actor.pt"
            save_checkpoint(actor, model, catalog, step=steps, phase="actor")
            configs = scheduled_matches(
                decks["train"],
                args.episodes,
                args.seed + iteration * 15485863,
                train_archetypes,
            )
            job_rng = random.Random(args.seed + iteration * 32452843)
            jobs = []
            # A few earlier versions per iteration, the recent ones more often:
            # every process then holds only these besides the current model.
            past = []
            if args.league > 0:
                league = CheckpointLeague(
                    directory / "league",
                    seed=args.seed + iteration * 49979687,
                    current_probability=0.0,
                )
                if league.snapshots():
                    past = sorted(
                        {league.sample(actor) for _ in range(args.league_opponents)}
                    )
            query_enabled = {
                name: not q.stop.is_set() and q.summary()["calls"] < q.budget
                for name, q in queues.items()
            }
            for i, match in enumerate(configs):
                seat = job_rng.randrange(2)
                specs = [{"kind": "heuristic"}, {"kind": "heuristic"}]
                specs[seat] = {
                    "kind": "model",
                    "checkpoint": str(actor),
                    "sample": True,
                    "train": True,
                }
                if pool is not None:
                    # The pool plays the parameters it shares with this process.
                    del specs[seat]["checkpoint"]
                if args.lookahead_labels:
                    # The engine's answer is recorded; the student still acts
                    # unless it was told to follow.
                    specs[seat]["lookahead"] = {
                        "label_rate": args.lookahead_labels,
                        "follow": args.lookahead_follow,
                        "samples": args.lookahead_samples,
                        "reply_from_hand": args.lookahead_reply_from_hand,
                        "guess": args.lookahead_guess,
                    }
                specs[1 - seat] = opponent_spec(
                    job_rng,
                    specs[seat],
                    self_play=args.self_play,
                    league=args.league,
                    past=past,
                )
                kind = (
                    "audit" if (iteration * args.episodes + i) % 5 == 0 else "adaptive"
                )
                query = query_enabled.get(kind, False)
                jobs.append(
                    RolloutJob(
                        match,
                        args.seed + iteration * args.episodes + i,
                        tuple(specs),
                        teacher_candidates=(1 if kind == "audit" else 4)
                        if query
                        else 0,
                        uniform_queries=kind == "audit",
                        excluded_cards=excluded,
                    )
                )
            seconds, outcomes = {}, {}
            if pool is not None:
                began = time.monotonic()
                collected = pool.collect(
                    jobs,
                    keep=None if args.keep_rollouts is None else max(
                        args.keep_rollouts, args.sequence_roots
                    ),
                    annotations={
                        "source": "adaptive_training",
                        "split": "train",
                        "actor_iteration": iteration,
                    },
                )
                seconds["collect"] = time.monotonic() - began
                seconds.update(collected["seconds"])
                outcomes = collected["outcomes"]
                failed, excluded_count = collected["failed"], collected["excluded"]
                submissions, lookahead_labels = 0, []
                writer.write(
                    directory / "rollouts" / f"iteration-{iteration:06d}.jsonl.gz",
                    collected["kept"][:args.keep_rollouts],
                    append=False,
                )
                if not collected["experiences"]:
                    raise RuntimeError(
                        "all episodes were invalid or contained held-out cards"
                    )
                began = time.monotonic()
                metrics = pool.train(optimizer, rng=rng)
                seconds["learn"] = time.monotonic() - began
                seconds.update(pool.seconds)
            else:
                episodes = collector.collect(jobs)
                # A game the engine could not finish teaches nothing; it is on disk.
                failed = sum(1 for episode in episodes if episode.get("error"))
                annotated = []
                submissions, excluded_count = 0, 0
                lookahead_labels = []
                # Randomize admission order separately from action/matchmaking RNGs.
                admission = list(range(len(episodes)))
                query_rng.shuffle(admission)
                for i in admission:
                    episode = episodes[i]
                    if episode.get("error"):
                        continue
                    kind = (
                        "audit" if (iteration * args.episodes + i) % 5 == 0 else "adaptive"
                    )
                    if has_excluded_cards(episode, excluded):
                        excluded_count += 1
                        for item in episode["steps"]:
                            item.pop("teacher_request", None)
                        continue
                    if kind in queues:
                        submissions += submit_candidates(
                            episode,
                            queues[kind],
                            actor,
                            "train",
                            coverage,
                            query_rng,
                            actor_iteration=iteration,
                        )
                    for number, item in enumerate(episode["steps"]):
                        label = "lookahead" in item and lookahead_label(
                            item["decision"], item["lookahead"]
                        )
                        if label:
                            seat = item["decision"]["actor_seat"]
                            lookahead_labels.append((
                                f"lookahead:{iteration}:{i}:{number}",
                                TrainingSample(
                                    item["decision"],
                                    episode["match_config"]["decks"][seat],
                                    label[0],
                                    0.0,
                                    acceptable_actions=label[1],
                                ),
                            ))
                for job, episode in zip(jobs, episodes, strict=True):
                    seats = {s for s, spec in enumerate(job.policies) if spec.get("train")}
                    episode.update(
                        source="adaptive_training",
                        split="train",
                        training_seats=sorted(seats),
                        actor_iteration=iteration,
                    )
                    annotated.append((episode, seats))
                # Nothing below changes a step of these games, so the file can be
                # written while the learner works; the checkpoint waits for it.
                writer.write(
                    directory / "rollouts" / f"iteration-{iteration:06d}.jsonl.gz",
                    episodes
                    if args.keep_rollouts is None
                    else episodes[: args.keep_rollouts],
                    append=False,
                )
                # A fixed initial-policy reference panel. Entire parent games and
                # their labels stay outside training, irrespective of learner drift.
                val_queue = queues.get("validation")
                if val_queue and iteration * 4 < val_queue.budget:
                    match = matches["unseen"][iteration % len(matches["unseen"])]
                    val_job = RolloutJob(
                        match,
                        args.seed + 2 * 10**12 + iteration,
                        (
                            {
                                "kind": "model",
                                "checkpoint": str(directory / "initial.pt"),
                                "sample": True,
                            },
                            {"kind": "heuristic"},
                        ),
                        teacher_candidates=4,
                        uniform_queries=True,
                        excluded_cards=excluded,
                    )
                    episode = collector.collect([val_job])[0]
                    if not has_excluded_cards(episode, excluded):
                        submit_candidates(
                            episode,
                            val_queue,
                            directory / "initial.pt",
                            "validation",
                            coverage,
                            query_rng,
                        )
                    else:
                        for item in episode["steps"]:
                            item.pop("teacher_request", None)
                    episode.update(
                        source="adaptive_training", split="validation", training_seats=[]
                    )
                    write_episodes(
                        directory / "validation" / f"iteration-{iteration:06d}.jsonl.gz",
                        [episode],
                        append=False,
                    )
                verifier = model if device == "cpu" else copy.deepcopy(model).to("cpu")
                experiences = build_ppo_experiences(
                    annotated, verifier, tensorizer, config, device="cpu"
                )
                if not experiences:
                    raise RuntimeError(
                        "all episodes were invalid or contained held-out cards"
                    )
                replay.add(training_labels(queues))
                replay.add(lookahead_labels)
                metrics = train_ppo_epochs(
                    model,
                    optimizer,
                    tensorizer,
                    experiences,
                    config,
                    device=device,
                    rng=rng,
                    auxiliary_sampler=replay.take,
                    # Few decisions are sampled when the lookahead plays, too few
                    # per minibatch to judge the policy's drift by.
                    kl_check="epoch" if args.lookahead_follow else "minibatch",
                )
            steps += metrics.updates
            sequence = {}
            if args.sequence_roots:
                began = time.monotonic()
                sequence = train_sequences(
                    collector, collected["kept"] if pool is not None else episodes,
                    actor, directory / "sequence" / f"iteration-{iteration:06d}.jsonl.gz",
                    model, tensorizer, optimizer, config,
                    roots=args.sequence_roots, device=device,
                    options={
                        "width": args.sequence_width,
                        "depth": args.sequence_depth,
                        "budget": args.sequence_budget,
                        "samples": args.sequence_samples,
                    },
                )
                steps += sequence["updates"]
                seconds["sequence"] = time.monotonic() - began
            replay.add(training_labels(queues))
            for _ in range(args.bc_updates if args.bc_coefficient > 0 else 0):
                samples = replay.take(args.batch_size, require_full=True)
                if not samples:
                    break
                train_batch(
                    model,
                    optimizer,
                    tensorizer,
                    samples,
                    config,
                    device,
                    behavior_clone=True,
                )
                steps += 1
            iteration += 1
            writer.wait()
            checkpoint()
            if args.league > 0 and iteration % args.league_every == 0:
                save_checkpoint(
                    directory / "league" / f"snapshot-{iteration:06d}.pt",
                    model,
                    catalog,
                    step=steps,
                    phase="league",
                )
            emit(
                metrics_path,
                {
                    "event": "update",
                    "iteration": iteration,
                    "games": iteration * args.episodes,
                    "teacher_submitted": submissions,
                    "lookahead_labels": len(lookahead_labels),
                    **({"sequence": sequence} if sequence else {}),
                    "teacher": teacher_summary(queues),
                    "expert_replay": replay.summary(),
                    "heldout_episodes_excluded": excluded_count,
                    "failed_episodes": failed,
                    "opponents": dict(
                        Counter(opponent_kind(job.policies) for job in jobs)
                    ),
                    **({"outcomes": outcomes} if outcomes else {}),
                    **({"seconds": seconds} if seconds else {}),
                    "ppo": asdict(metrics),
                },
            )
            if iteration % args.eval_every == 0:
                assess("evaluation")
            for queue in queues.values():
                for future in queue.futures:
                    if future.done():
                        future.result()
        for queue in queues.values():
            queue.close()
        replay.add(training_labels(queues))
        checkpoint()
        result = assess("final")
        result["target_iterations_reached"] = iteration >= args.iterations
        (directory / "result.json").write_text(json.dumps(result, indent=2))
    finally:
        for queue in queues.values():
            queue.close()
        collector.close()
        if pool is not None:
            pool.close()
        writer.close()
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)


if __name__ == "__main__":
    main()
