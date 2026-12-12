from __future__ import annotations

import gzip
import hashlib
import json
import random
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any


def contains_excluded_cards(value: Any, excluded: frozenset[str]) -> bool:
    if not excluded:
        return False
    if isinstance(value, str):
        return value in excluded
    if isinstance(value, dict):
        return any(contains_excluded_cards(item, excluded) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(contains_excluded_cards(item, excluded) for item in value)
    return False


# Where a game carries the answer to "does it hold one of these cards".
_EXCLUDED_MARK = "excluded_cards_check"


@lru_cache(maxsize=8)
def _excluded_digest(excluded: frozenset[str]) -> str:
    return hashlib.sha256("\n".join(sorted(excluded)).encode()).hexdigest()


def has_excluded_cards(episode: dict[str, Any], excluded: frozenset[str]) -> bool:
    """`contains_excluded_cards` for a whole game, walked once and kept on it.

    A game is hundreds of kilobytes of nested values, and several stages ask
    the same question of it. The answer is for the game as it was played: what
    is attached to it afterwards (a split, a teacher's label) names no cards.
    An answer left for another set of cards is not used.
    """

    if not excluded:
        return False
    cards = _excluded_digest(excluded)
    mark = episode.get(_EXCLUDED_MARK)
    if mark is not None and mark["cards"] == cards:
        return mark["found"]
    found = any(
        contains_excluded_cards(value, excluded)
        for key, value in episode.items()
        if key != _EXCLUDED_MARK
    )
    episode[_EXCLUDED_MARK] = {"cards": cards, "found": found}
    return found


@dataclass
class TrainingSample:
    decision: dict[str, Any]
    self_deck: list[str]
    action_index: int
    target: float
    weight: float = 1.0
    acceptable_actions: tuple[int, ...] = ()
    mechanism: str = "gameplay"
    action_support: tuple[int, ...] = ()


def _for_disk(episode: dict[str, Any]) -> dict[str, Any]:
    """The episode as a file keeps it, in a dictionary of its own.

    The packed tensors a rollout worker attached belong to one encoder and one
    run; a file keeps the decisions themselves, from which any encoder can
    rebuild them. The answer about excluded cards belongs to one set of cards.
    """
    row = {key: value for key, value in episode.items() if key != _EXCLUDED_MARK}
    steps = row.get("steps") or []
    if any("encoding" in step for step in steps):
        row["steps"] = [
            {key: value for key, value in step.items() if key != "encoding"}
            for step in steps
        ]
    return row


def write_episodes(
    path: str | Path,
    episodes: Iterable[dict[str, Any]],
    *,
    append: bool = True,
) -> int:
    """Write newline-delimited episodes to a gzip shard.

    Iteration-scoped training shards use ``append=False`` so resuming an
    interrupted iteration replaces its stale rollout instead of silently
    concatenating a second batch under the same filename.
    """

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    output_path = path if append else path.with_name(f".{path.name}.tmp")
    count = 0
    try:
        with gzip.open(
            output_path, "at" if append else "wt", encoding="utf-8"
        ) as output:
            for episode in episodes:
                output.write(json.dumps(_for_disk(episode), separators=(",", ":")))
                output.write("\n")
                count += 1
        if not append:
            output_path.replace(path)
    except BaseException:
        if not append:
            output_path.unlink(missing_ok=True)
        raise
    return count


class BackgroundWriter:
    """Writes shards off the caller's thread, one at a time and in order.

    Turning a batch of games into text and compressing it takes seconds in
    which the caller could be training. What is written is the games as they
    are when `write` is called: marking a game or replacing its steps later
    does not reach the file, changing a step in place might.
    """

    def __init__(self) -> None:
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="episodes")
        self._pending: list[Future[int]] = []

    def write(
        self,
        path: str | Path,
        episodes: Iterable[dict[str, Any]],
        *,
        append: bool = True,
    ) -> None:
        rows = [_for_disk(episode) for episode in episodes]
        self._pending.append(
            self._pool.submit(write_episodes, path, rows, append=append)
        )

    def wait(self) -> int:
        """Block until everything handed over is on disk; raise what failed."""
        pending, self._pending = self._pending, []
        return sum(future.result() for future in pending)

    def close(self) -> None:
        try:
            self.wait()
        finally:
            self._pool.shutdown(wait=True)


def read_episodes(paths: Sequence[str | Path]) -> Iterator[dict[str, Any]]:
    for value in paths:
        path = Path(value)
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", encoding="utf-8") as source:
            for line in source:
                if line.strip():
                    yield json.loads(line)


def episode_samples(
    episode: dict[str, Any],
    *,
    behavior_clone: bool = False,
) -> Iterator[TrainingSample]:
    if episode.get("truncated") and not behavior_clone:
        return
    if str(episode.get("source", "")).startswith("synthetic_"):
        raise ValueError("retired synthetic curriculum is not accepted")
    decks = episode["match_config"]["decks"]
    rewards = episode.get("rewards", [0.0, 0.0])
    for step in episode.get("steps", []):
        if behavior_clone and episode.get("source") == "adaptive_training":
            teacher = step.get("teacher")
            if not teacher or teacher.get("status") != "validated":
                continue
            label = teacher["label"]
            step = {**step, "action_index": label["action_index"],
                    "acceptable_actions": label["acceptable_actions"]}
        seat = int(step["decision"]["actor_seat"])
        yield TrainingSample(
            decision=step["decision"],
            self_deck=list(decks[seat]),
            action_index=int(step["action_index"]),
            target=float(rewards[seat]),
            weight=float(step.get("weight", 1.0)),
            acceptable_actions=tuple(
                int(index) for index in step.get("acceptable_actions", ())
            ),
            mechanism=str(episode.get("mechanism", "gameplay")),
            action_support=tuple(
                int(index) for index in step.get("action_support", ())
            ),
        )


def stream_samples(
    paths: Sequence[str | Path],
    *,
    behavior_clone: bool = False,
    shuffle_buffer: int = 4096,
    seed: int = 0,
    expected_pack_hash: str | None = None,
    expected_engine_build: str | None = None,
    excluded_cards: Sequence[str] = (),
    for_evaluation: bool = False,
) -> Iterator[TrainingSample]:
    if for_evaluation and (expected_pack_hash is None or expected_engine_build is None):
        raise ValueError("evaluation data requires explicit pack and engine versions")
    rng = random.Random(seed)
    buffer: list[TrainingSample] = []
    for episode in read_episodes(paths):
        if (
            expected_pack_hash is not None
            and episode.get("pack_hash") != expected_pack_hash
        ):
            raise ValueError(
                "training data card pack differs; regenerate or explicitly migrate data"
            )
        if (
            expected_engine_build is not None
            and episode.get("engine_build") != expected_engine_build
        ):
            raise ValueError(
                "training data engine differs; regenerate or explicitly migrate data"
            )
        if contains_excluded_cards(episode, frozenset(excluded_cards)):
            raise ValueError("supervised training data contains held-out cards")
        if (
            (episode.get("held_out_evaluation") or episode.get("split") in {"validation", "test"})
            and not for_evaluation
        ):
            raise ValueError("evaluation-only examples cannot be used for training")
        for sample in episode_samples(episode, behavior_clone=behavior_clone):
            buffer.append(sample)
            if len(buffer) >= shuffle_buffer:
                index = rng.randrange(len(buffer))
                yield buffer.pop(index)
    rng.shuffle(buffer)
    yield from buffer


class ReplayBuffer:
    def __init__(self, capacity: int, seed: int = 0) -> None:
        self._items: deque[TrainingSample] = deque(maxlen=capacity)
        self._rng = random.Random(seed)

    def extend_episode(self, episode: dict[str, Any]) -> int:
        before = len(self._items)
        self._items.extend(episode_samples(episode))
        return len(self._items) - before

    def extend(self, values: Iterable[TrainingSample]) -> None:
        self._items.extend(values)

    def sample(self, count: int) -> list[TrainingSample]:
        if count > len(self._items):
            raise ValueError(
                f"requested {count} samples from replay of size {len(self._items)}"
            )
        return self._rng.sample(list(self._items), count)

    def __len__(self) -> int:
        return len(self._items)
