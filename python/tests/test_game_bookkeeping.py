"""A game is checked for excluded cards once, and written off the main thread."""

from __future__ import annotations

import gzip
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from hearth_env.training import trajectory
from hearth_env.training.trajectory import (
    BackgroundWriter,
    contains_excluded_cards,
    has_excluded_cards,
    read_episodes,
    write_episodes,
)


def game(card: str) -> dict:
    return {
        "seed": 7,
        "match_config": {"decks": [["CS2_120"], ["CS2_121"]]},
        "steps": [
            {"decision": {"observation": {"entities": [{"card_id": card}]}}},
        ],
    }


class OnceTests(unittest.TestCase):
    def test_answer_is_that_of_the_plain_walk(self) -> None:
        excluded = frozenset({"OG_027"})
        for card in ("OG_027", "CS2_122"):
            episode = game(card)
            self.assertEqual(
                has_excluded_cards(episode, excluded),
                contains_excluded_cards(game(card), excluded),
            )

    def test_a_game_is_walked_once(self) -> None:
        excluded = frozenset({"OG_027"})
        episode = game("OG_027")
        with mock.patch.object(
            trajectory, "contains_excluded_cards", wraps=contains_excluded_cards
        ) as walk:
            self.assertTrue(has_excluded_cards(episode, excluded))
            calls = walk.call_count
            self.assertTrue(has_excluded_cards(episode, excluded))
            self.assertTrue(has_excluded_cards(episode, frozenset({"OG_027"})))
            self.assertEqual(walk.call_count, calls)

    def test_an_answer_for_other_cards_is_not_used(self) -> None:
        episode = game("OG_027")
        self.assertFalse(has_excluded_cards(episode, frozenset({"CS2_999"})))
        self.assertTrue(has_excluded_cards(episode, frozenset({"OG_027"})))
        self.assertFalse(has_excluded_cards(episode, frozenset({"CS2_999"})))

    def test_no_excluded_cards_leaves_the_game_alone(self) -> None:
        episode = game("OG_027")
        self.assertFalse(has_excluded_cards(episode, frozenset()))
        self.assertEqual(episode, game("OG_027"))

    def test_the_answer_stays_out_of_files(self) -> None:
        episode = game("OG_027")
        has_excluded_cards(episode, frozenset({"OG_027"}))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "games.jsonl.gz"
            write_episodes(path, [episode], append=False)
            self.assertEqual(list(read_episodes([path])), [game("OG_027")])


class WorkerTests(unittest.TestCase):
    def test_the_worker_answers_for_the_job(self) -> None:
        from hearth_env.training import rollout

        played = game("OG_027")
        job = rollout.RolloutJob(
            {}, 7, ({"kind": "heuristic"}, {"kind": "heuristic"}),
            excluded_cards=frozenset({"OG_027"}),
        )
        with (
            mock.patch.object(rollout, "_WORKER_ENV", object()),
            mock.patch.object(rollout, "_policy", return_value=None),
            mock.patch.object(rollout, "play_episode", return_value=played),
        ):
            episode = rollout._worker_play(job)
        with mock.patch.object(trajectory, "contains_excluded_cards") as walk:
            self.assertTrue(has_excluded_cards(episode, frozenset({"OG_027"})))
            walk.assert_not_called()

    def test_a_failed_game_is_returned_as_it_was(self) -> None:
        from hearth_env.training import rollout

        played = {**game("OG_027"), "error": {"message": "boom"}}
        job = rollout.RolloutJob(
            {}, 7, ({"kind": "heuristic"}, {"kind": "heuristic"}),
            excluded_cards=frozenset({"OG_027"}),
        )
        with (
            mock.patch.object(rollout, "_WORKER_ENV", object()),
            mock.patch.object(rollout, "_policy", return_value=None),
            mock.patch.object(rollout, "play_episode", return_value=played),
        ):
            episode = rollout._worker_play(job)
        self.assertEqual(set(episode), {"seed", "match_config", "steps", "error"})


class BackgroundWriterTests(unittest.TestCase):
    def test_file_equals_a_direct_write(self) -> None:
        episodes = [game("OG_027"), game("CS2_122")]
        with tempfile.TemporaryDirectory() as folder:
            direct, background = Path(folder) / "a.jsonl.gz", Path(folder) / "b.jsonl.gz"
            write_episodes(direct, episodes, append=False)
            writer = BackgroundWriter()
            writer.write(background, episodes, append=False)
            self.assertEqual(writer.wait(), 2)
            writer.close()
            with gzip.open(direct, "rt") as a, gzip.open(background, "rt") as b:
                self.assertEqual(a.read(), b.read())

    def test_the_write_happens_on_another_thread(self) -> None:
        seen = []
        real = write_episodes

        def spy(*args, **kwargs):
            seen.append(threading.current_thread())
            return real(*args, **kwargs)

        with tempfile.TemporaryDirectory() as folder:
            with mock.patch.object(trajectory, "write_episodes", spy):
                writer = BackgroundWriter()
                writer.write(Path(folder) / "a.jsonl.gz", [game("OG_027")], append=False)
                writer.close()
        self.assertEqual(len(seen), 1)
        self.assertIsNot(seen[0], threading.current_thread())

    def test_later_marks_do_not_reach_the_file(self) -> None:
        episode = game("OG_027")
        release = threading.Event()
        real = write_episodes

        def held(*args, **kwargs):
            release.wait(10)
            return real(*args, **kwargs)

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "a.jsonl.gz"
            with mock.patch.object(trajectory, "write_episodes", held):
                writer = BackgroundWriter()
                writer.write(path, [episode], append=False)
                has_excluded_cards(episode, frozenset({"OG_027"}))
                episode["split"] = "train"
                release.set()
                writer.close()
            with gzip.open(path, "rt") as source:
                self.assertEqual(json.loads(source.read()), game("OG_027"))

    def test_a_failed_write_is_raised_on_wait(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            writer = BackgroundWriter()
            blocked = Path(folder) / "file"
            blocked.write_text("not a folder")
            writer.write(blocked / "a.jsonl.gz", [game("OG_027")], append=False)
            with self.assertRaises(OSError):
                writer.wait()
            writer.close()


if __name__ == "__main__":
    unittest.main()
