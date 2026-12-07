"""Games over the whole card pool, for learning what cards do.

Curated training decks use about a quarter of the cards. A card encoder that
is only trained on them never sees most effect words, so it cannot be expected
to understand a card from outside those decks. This generator plays random
class-legal decks drawn from every collectible card, and sets a fraction of
the cards aside:

* ``train/`` games never contain a held-out card;
* ``held_out/`` games build a third of each deck from held-out cards.

A model trained on ``train/`` and scored on plays of held-out cards measures
generalisation to cards it has never seen. Both seats are the Rust bot with
some random actions mixed in; the data is about effects, not about good play.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import time
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from hearth_env import HearthEnv

from .adaptive import deck_paths
from .catalog import CardCatalog
from .decks import DEFAULT_HERO_POWERS, Deck, DeckPool, match_config
from .rollout import ParallelCollector, RolloutJob
from .trajectory import write_episodes

CURVE = ((0, 2, 10), (3, 4, 10), (5, 6, 6), (7, 100, 4))
DECK_SIZE = sum(count for _, _, count in CURVE)


def held_out_cards(cards: Sequence[str], fraction: float, seed: int) -> list[str]:
    """Deterministic per-card assignment, stable when the card pool grows."""
    if not 0 <= fraction < 1:
        raise ValueError("held-out fraction must be in [0, 1)")

    def share(card: str) -> float:
        digest = hashlib.blake2b(f"{seed}\0{card}".encode(), digest_size=8).digest()
        return int.from_bytes(digest, "little") / 2**64

    return sorted(card for card in cards if share(card) < fraction)


class RandomDecks:
    """Class-legal decks on a mana curve; ``featured`` cards are placed first."""

    def __init__(
        self,
        pool: DeckPool,
        allowed: frozenset[str],
        featured: frozenset[str] = frozenset(),
    ) -> None:
        self.pool = pool
        self.definitions = {
            card: entry["definition"] for card, entry in pool.catalog.entries.items()
        }
        self.classes = sorted(pool._pools)
        self.ordinary = {
            name: [card for card in cards if card in allowed]
            for name, cards in pool._pools.items()
        }
        self.featured = {
            name: [card for card in cards if card in featured]
            for name, cards in pool._pools.items()
        }
        self.curved = {
            (name, low): [
                card
                for card in cards
                if low <= self.definitions[card].get("cost", 0) <= high
            ]
            for name, cards in self.ordinary.items()
            for low, high, _ in CURVE
        }

    def sample(self, rng: random.Random, featured_count: int = 0) -> Deck:
        card_class = rng.choice(self.classes)
        cards: list[str] = []
        counts: Counter[str] = Counter()

        def legal(card: str) -> bool:
            limit = 1 if self.definitions[card].get("rarity") == "legendary" else 2
            if counts[card] >= limit:
                return False
            # Only death knight cards have rune costs to reconcile.
            return not self.definitions[card].get("rune_cost") or self.pool._runes_fit(
                [*cards, card]
            )

        def add(candidates: list[str]) -> bool:
            # Almost every candidate is legal: try a few before scanning all.
            for _ in range(8):
                if candidates and legal(card := rng.choice(candidates)):
                    break
            else:
                candidates = [card for card in candidates if legal(card)]
                if not candidates:
                    return False
                card = rng.choice(candidates)
            cards.append(card)
            counts[card] += 1
            return True

        for _ in range(featured_count):
            if not add(self.featured[card_class]):
                break
        slots = [low for low, _, count in CURVE for _ in range(count)]
        rng.shuffle(slots)
        for low in slots[: DECK_SIZE - len(cards)]:
            if not (
                add(self.curved[card_class, low]) or add(self.ordinary[card_class])
            ):
                raise ValueError(f"not enough legal cards to construct {card_class}")
        rng.shuffle(cards)
        return Deck(
            name=f"random-{card_class}",
            card_class=card_class,
            cards=tuple(cards),
            hero_power=DEFAULT_HERO_POWERS[card_class],
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--output", required=True)
    parser.add_argument("--data", default="data")
    parser.add_argument("--decks", default="decks/frozen_throne")
    parser.add_argument("--train-games", type=int, default=20_000)
    parser.add_argument("--held-out-games", type=int, default=4_000)
    parser.add_argument("--held-out-fraction", type=float, default=0.1)
    parser.add_argument("--featured-cards", type=int, default=10,
                        help="Held-out cards placed in each deck of a held-out game")
    parser.add_argument("--epsilon", type=float, default=0.25,
                        help="Share of decisions taken uniformly at random")
    parser.add_argument("--workers", type=int, default=16)
    parser.add_argument("--shard-games", type=int, default=250)
    parser.add_argument("--max-steps", type=int, default=1000)
    parser.add_argument("--history-limit", type=int, default=96)
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args()
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=False)

    first = Deck.from_file(deck_paths(args.decks, "regular")[0])
    base = match_config(first, first)
    env = HearthEnv(args.data, base, history_limit=args.history_limit)
    catalog = CardCatalog.build(env.card_catalog, env.pack_hash)
    pool = DeckPool(
        catalog, [first], seed=args.seed, curated_probability=0.0,
        perturb_probability=0.0, card_pool="all",
    )
    deckable = sorted({card for cards in pool._pools.values() for card in cards})
    held = frozenset(held_out_cards(deckable, args.held_out_fraction, args.seed))
    seen = frozenset(deckable) - held
    decks = RandomDecks(pool, seen, held)
    split = {
        "held_out_cards": sorted(held),
        "deckable_cards": len(deckable),
        "fraction": args.held_out_fraction,
        "seed": args.seed,
        "pack_hash": env.pack_hash,
    }
    (output / "split.json").write_text(json.dumps(split, indent=2))

    rng = random.Random(args.seed)
    manifest: dict[str, Any] = {
        "arguments": vars(args),
        "engine_build": env.engine_build,
        "pack_hash": env.pack_hash,
        "observation_schema_version": env.observation_schema_version,
        "held_out_cards": len(held),
        "splits": {},
    }
    started = time.time()
    with ParallelCollector(
        args.data, base, workers=args.workers, max_steps=args.max_steps,
        history_limit=args.history_limit, max_failures=10**9,
    ) as collector:
        for name, games, featured in (
            ("train", args.train_games, 0),
            ("held_out", args.held_out_games, args.featured_cards),
        ):
            jobs = []
            for index in range(games):
                match = match_config(
                    decks.sample(rng, featured), decks.sample(rng, featured)
                )
                policies = tuple(
                    {"kind": "heuristic", "epsilon": args.epsilon} for _ in range(2)
                )
                jobs.append(RolloutJob(match, rng.randrange(2**31), policies))
            kept = failed = truncated = steps = shard = 0
            pending: list[dict[str, Any]] = []

            def flush() -> None:
                nonlocal shard, pending
                if pending:
                    write_episodes(
                        output / name / f"shard-{shard:05d}.jsonl.gz", pending,
                        append=False,
                    )
                    shard += 1
                    pending = []

            for episode in collector.iter_collect(jobs):
                if episode.get("error"):
                    failed += 1
                    continue
                if episode["truncated"]:
                    truncated += 1
                    continue
                episode.update(source="transition_random_decks", card_split=name)
                kept += 1
                steps += len(episode["steps"])
                pending.append(episode)
                if len(pending) >= args.shard_games:
                    flush()
                    print(
                        f"{name}: games={kept}/{games} failed={failed} "
                        f"minutes={(time.time() - started) / 60:.1f}",
                        flush=True,
                    )
            flush()
            manifest["splits"][name] = {
                "games": kept, "failed": failed, "truncated": truncated,
                "decisions": steps, "shards": shard,
            }
            (output / "manifest.json").write_text(json.dumps(manifest, indent=2))
    manifest["minutes"] = (time.time() - started) / 60
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2))
    print(json.dumps(manifest["splits"], indent=2))


if __name__ == "__main__":
    main()
