"""Small synthetic checks for the offline transfer study, no trained files needed."""

import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from exit_transfer import ARMS, persist, pools, read, schedule, select
from exit_transfer_report import paired_rows, turns


class TransferTest(unittest.TestCase):
    def test_sampling_controls_length_and_win_count_per_update(self):
        rows = [
            {
                "key": i,
                "seed": i,
                "changed": i < 2600,
                "win": i < 172 or i >= 2600,
                "moves": [1] * (1 + i % 5),
            }
            for i in range(3200)
        ]
        sources = pools(rows)
        small = schedule(sources["small"], 4)
        broad = schedule(sources["broad"], 1)
        self.assertEqual(len(broad), 128)
        self.assertEqual(len({r["key"] for b in small for r in b}), 512)
        self.assertEqual(len({r["key"] for b in broad for r in b}), 2048)
        for left, right in zip(small, broad, strict=True):
            self.assertEqual(
                [(r["win"], len(r["moves"])) for r in left],
                [(r["win"], len(r["moves"])) for r in right],
            )
        self.assertTrue(all(r["win"] for r in sources["guard"][0]))
        self.assertEqual(len({r["seed"] for r in sources["probe"][0]}), 32)
        self.assertEqual(len({r["seed"] for r in sources["wide"][0]}), 128)
        self.assertEqual(sources["probe"][0], sources["wide"][0][:32])

    def test_dev_choice_uses_turns_then_actions_and_locks_choice(self):
        with TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            out = Path(tmp)
            counts = {name: {"all": int(name in ("wins", "guard"))} for name in ARMS}
            for name in ARMS:
                matches = {"standard": 100, "wins": 1, "guard": 2}.get(name, 0)
                persist(
                    out / "scores" / f"{name}-dev.json",
                    {"sha": name, "all": {"count": matches}},
                )
            dev = {"models": {name: name for name in ARMS}, "stats": counts}
            persist(out / "finish-dev.json", dev)
            select(out)
            self.assertEqual(read(out / "selection.json")["winner"], "guard")
            counts["wins"]["all"] += 1
            persist(out / "finish-dev.json", dev)
            with self.assertRaises(ValueError):
                select(out)

    def test_require_three_wins_and_keep_game_clusters(self):
        rows = [
            {
                "game_seed": 5,
                "scores": {"initial": [True] * 3, "fast": [True, False, True]},
            },
            {"game_seed": 5, "scores": {"initial": [False] * 3, "fast": [True] * 3}},
        ]
        result = turns(rows, "fast")
        self.assertEqual((result["gained"], result["lost"]), (1, 1))
        self.assertEqual(result["groups"], 1)
        self.assertEqual(result["ci95"], [0, 0])
        with self.assertRaises(ValueError):
            paired_rows([1], [1, 0], [0])
        rows[0]["scores"]["fast"] = [True, True]
        with self.assertRaises(ValueError):
            turns(rows, "fast")


if __name__ == "__main__":
    unittest.main()
