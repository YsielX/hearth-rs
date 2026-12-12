"""Whom the trained seat of a training game meets."""

from __future__ import annotations

import random
import unittest
from collections import Counter

from hearth_env.training.study import opponent_kind, opponent_spec

MINE = {"kind": "model", "sample": True, "train": True}


class OpponentTest(unittest.TestCase):
    def test_without_shares_it_is_the_bot_and_no_random_number_is_drawn(self):
        rng = random.Random(1)
        before = rng.getstate()
        self.assertEqual(
            opponent_spec(rng, MINE, self_play=0.0, league=0.0, past=["a.pt"]),
            {"kind": "heuristic"},
        )
        self.assertEqual(rng.getstate(), before)

    def test_the_shares_are_those_asked_for(self):
        rng = random.Random(2)
        kinds = Counter()
        for _ in range(4000):
            other = opponent_spec(rng, MINE, self_play=0.5, league=0.3, past=["a.pt", "b.pt"])
            kinds[opponent_kind((MINE, other))] += 1
        self.assertAlmostEqual(kinds["self"] / 4000, 0.5, delta=0.03)
        self.assertAlmostEqual(kinds["league"] / 4000, 0.3, delta=0.03)
        self.assertAlmostEqual(kinds["heuristic"] / 4000, 0.2, delta=0.03)

    def test_against_itself_both_seats_are_trained_on_separate_specs(self):
        other = opponent_spec(random.Random(0), MINE, self_play=1.0, league=0.0, past=[])
        self.assertEqual(other, MINE)
        self.assertIsNot(other, MINE)
        self.assertEqual(opponent_kind((MINE, other)), "self")

    def test_an_earlier_version_is_not_trained_and_samples(self):
        other = opponent_spec(random.Random(0), MINE, self_play=0.0, league=1.0, past=["a.pt"])
        self.assertEqual(other, {"kind": "model", "checkpoint": "a.pt", "sample": True})
        self.assertEqual(opponent_kind((other, MINE)), "league")

    def test_an_empty_league_falls_back_to_the_bot(self):
        other = opponent_spec(random.Random(0), MINE, self_play=0.0, league=1.0, past=[])
        self.assertEqual(other, {"kind": "heuristic"})


if __name__ == "__main__":
    unittest.main()
