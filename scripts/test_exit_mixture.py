"""Synthetic invariants of the mixture design and paired reporting."""

import unittest

from exit_mixture import BATCH, RATES, SEEDS, STEPS, choose, count, name, schedules
from exit_mixture_report import mixture_weights, paired


class MixtureTest(unittest.TestCase):
    def test_paired_nested_rates(self):
        rows = [
            {
                "key": i,
                "moves": [0] * (1 + i % 7),
                "win": i < 171 or i >= 2100,
                "changed": i < 2100,
            }
            for i in range(3000)
        ]
        for seed in SEEDS:
            plan = schedules(rows, seed)
            previous = set()
            for rate in RATES:
                batches = plan[rate]
                self.assertEqual(len(batches), STEPS)
                hard = set()
                for t, b in enumerate(batches):
                    self.assertEqual(len(b), BATCH)
                    for j, r in enumerate(b):
                        self.assertEqual(len(r["moves"]), len(plan[0][t][j]["moves"]))
                        if r["win"] and r["changed"]:
                            hard.add((t, j))
                            self.assertIs(r, plan[100][t][j])
                        else:
                            self.assertIs(r, plan[0][t][j])
                self.assertEqual(len(hard), count(rate))
                self.assertTrue(previous <= hard)
                previous = hard
                self.assertEqual(
                    mixture_weights(batches)["unique_hard"], 171 if rate else 0
                )

    def test_weights_use_normalized_batch_lengths(self):
        def row(key, length, win, changed):
            return {"key": key, "moves": [0] * length, "win": win, "changed": changed}

        data = [
            [row(0, 1, True, True)],
            [row(1, 10, False, True)],
            [row(2, 3, True, False)],
        ]
        self.assertAlmostEqual(mixture_weights(data)["weight_share"], 1 / 1.75)

    def test_clustered_pairing_keeps_replicates_on_same_games(self):
        # Complete positive and negative replicates cancel on each source game.
        result = paired([[1, 0, 1], [0, 1, 0]], [[0, 1, 0], [1, 0, 1]], [0, 1, 1])
        self.assertEqual(result["clusters"], 2)
        self.assertEqual(result["ci95"], [0, 0])
        with self.assertRaises(ValueError):
            paired([[1, 0]], [[0, 1], [1, 0]], [0, 1])

    def test_selection_uses_aggregates_and_fixed_first_replica(self):
        scores = {
            name(i, p): [p in (0, 100) or (p in (25, 50) and i > 0)] * 3
            for p in RATES
            for i in range(3)
        }
        result = choose([{"scores": scores}])
        self.assertEqual(result["name"], name(0, 25))


if __name__ == "__main__":
    unittest.main()
