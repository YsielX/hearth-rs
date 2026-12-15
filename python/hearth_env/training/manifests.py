from __future__ import annotations

import hashlib
import json
import random
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from .catalog import CardCatalog
from .decks import Deck, DeckPool


def deck_fingerprint(deck: Deck) -> str:
    payload = {
        "class": deck.card_class,
        "cards": sorted(deck.cards),
        "hero_power": deck.hero_power,
        "unrestricted": deck.unrestricted,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def load_split_paths(path: str | Path, split: str) -> list[str]:
    manifest = json.loads(Path(path).read_text(encoding="utf-8"))
    if split not in {"train", "validation", "test"}:
        raise ValueError(f"unknown deck split: {split}")
    records = manifest["splits"][split]
    if not records:
        raise ValueError(f"deck split is empty: {split}")
    result = []
    for record in records:
        deck_path = Path(record["path"])
        if not deck_path.is_absolute():
            deck_path = Path(path).parent / deck_path
        deck = Deck.from_file(deck_path)
        if record.get("fingerprint") and record["fingerprint"] != deck_fingerprint(
            deck
        ):
            raise ValueError(f"deck changed since split creation: {deck_path}")
        result.append(str(deck_path))
    return result


def _source_cards(path: Path) -> Counter[str]:
    value = json.loads(path.read_text(encoding="utf-8"))
    result: Counter[str] = Counter()
    for card in value.get("source_cards", []):
        result[str(card["name"]).strip().casefold()] += int(card["count"])
    if not result:
        result.update(str(card_id) for card_id in value["cards"])
    return result


def _replacement_distance(one: Counter[str], two: Counter[str]) -> int:
    common = sum((one & two).values())
    return max(sum(one.values()), sum(two.values())) - common


def _components(cards: list[Counter[str]]) -> list[int]:
    """For each list, the first list it is joined to by steps of <=4 replacements."""
    parents = list(range(len(cards)))

    def find(index: int) -> int:
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    def union(left: int, right: int) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parents[right_root] = left_root

    for left in range(len(cards)):
        for right in range(left + 1, len(cards)):
            if _replacement_distance(cards[left], cards[right]) <= 4:
                union(left, right)
    return [find(index) for index in range(len(cards))]


def _clusters(paths: list[Path]) -> list[list[Path]]:
    roots = _components([_source_cards(path) for path in paths])
    grouped: dict[int, list[Path]] = defaultdict(list)
    for root, path in zip(roots, paths, strict=True):
        grouped[root].append(path)
    return [sorted(group) for group in grouped.values()]


def archetype_labels(decks: list[Deck]) -> list[str]:
    """One label per deck; decks of a class share it when they are near-duplicates.

    The rule is the deck split's: lists joined by steps of at most four
    replaced cards are one archetype.
    """
    labels = [""] * len(decks)
    by_class: dict[str, list[int]] = defaultdict(list)
    for index, deck in enumerate(decks):
        by_class[deck.card_class].append(index)
    for card_class, members in by_class.items():
        roots = _components([Counter(decks[index].cards) for index in members])
        for index, root in zip(members, roots, strict=True):
            labels[index] = f"{card_class}-{root}"
    return labels


def _deck_record(deck: Deck, path: Path | None = None) -> dict[str, Any]:
    value: dict[str, Any] = {
        "name": deck.name,
        "class": deck.card_class,
        "cards": list(deck.cards),
        "hero_power": deck.hero_power,
        "unrestricted": deck.unrestricted,
        "archetype": deck.archetype,
    }
    if path is not None:
        value["path"] = str(path)
    return value


def write_deck_split(
    paths: list[str | Path],
    output_dir: str | Path,
    catalog: CardCatalog,
    *,
    seed: int,
    prior_train: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Cluster near-duplicate source lists, then split whole clusters by class."""

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    normalized = sorted(Path(path).resolve() for path in paths)
    by_class: dict[str, list[Path]] = defaultdict(list)
    for path in normalized:
        by_class[Deck.from_file(path).card_class].append(path)

    rng = random.Random(seed)
    assignments: dict[str, list[dict[str, Any]]] = {
        "train": [],
        "validation": [],
        "test": [],
    }
    cluster_records: list[dict[str, Any]] = []
    for card_class, class_paths in sorted(by_class.items()):
        clusters = _clusters(class_paths)
        rng.shuffle(clusters)
        count = len(clusters)
        validation_count = max(1, round(count * 0.15)) if count >= 3 else 0
        test_count = max(1, round(count * 0.15)) if count >= 3 else 0
        if prior_train:
            # Keep whole clusters containing a previously trained list in
            # train. Shuffle within the two partitions stays seed-dependent.
            seen = [
                any(deck_fingerprint(Deck.from_file(p)) in prior_train for p in group)
                for group in clusters
            ]
            clusters = [group for _, group in sorted(
                zip(seen, clusters, strict=True), key=lambda item: not item[0]
            )]
            available = count - sum(seen)
            validation_count = min(validation_count, (available + 1) // 2)
            test_count = min(test_count, available // 2)
        if validation_count + test_count >= count:
            validation_count, test_count = 1, 1
        train_count = count - validation_count - test_count
        splits = (
            ["train"] * train_count
            + ["validation"] * validation_count
            + ["test"] * test_count
        )
        for class_index, (cluster, split) in enumerate(
            zip(clusters, splits, strict=True)
        ):
            digest = hashlib.sha256(
                "\0".join(str(path) for path in cluster).encode()
            ).hexdigest()[:12]
            cluster_id = f"{card_class}-{class_index:03d}-{digest}"
            members = []
            for path in cluster:
                record = {
                    "path": str(path),
                    "name": Deck.from_file(path).name,
                    "class": card_class,
                    "cluster": cluster_id,
                    "fingerprint": deck_fingerprint(Deck.from_file(path)),
                }
                assignments[split].append(record)
                members.append(str(path))
            cluster_records.append(
                {
                    "id": cluster_id,
                    "class": card_class,
                    "split": split,
                    "members": members,
                }
            )

    manifest = {
        "format_version": 2,
        "pack_hash": catalog.pack_hash,
        "seed": seed,
        "distance": "30 minus multiset intersection; connected at <=4 replacements",
        "clusters": cluster_records,
        "splits": assignments,
    }
    (output_dir / "deck_split_manifest.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8"
    )

    train_decks = [Deck.from_file(item["path"]) for item in assignments["train"]]
    validation_decks = [
        Deck.from_file(item["path"]) for item in assignments["validation"]
    ]
    (output_dir / "eval_seen.json").write_text(
        json.dumps([_deck_record(deck) for deck in train_decks], indent=2),
        encoding="utf-8",
    )
    (output_dir / "eval_unseen.json").write_text(
        json.dumps([_deck_record(deck) for deck in validation_decks], indent=2),
        encoding="utf-8",
    )
    pool = DeckPool(catalog, train_decks, seed=seed)
    perturbed = [pool.perturb(deck, 0.2) for deck in train_decks]
    (output_dir / "eval_perturbed.json").write_text(
        json.dumps([_deck_record(deck) for deck in perturbed], indent=2),
        encoding="utf-8",
    )
    return manifest
