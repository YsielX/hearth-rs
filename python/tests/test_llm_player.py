"""A seat that asks a language model, here a stand-in program, for every choice."""

from __future__ import annotations

import json
import stat
import tempfile
import unittest
from pathlib import Path

from hearth_env import HearthEnv
from hearth_env.training.llm_eval import usage
from hearth_env.training.llm_player import LlmPolicy
from hearth_env.training.policies import HeuristicPolicy
from hearth_env.training.rollout import play_episode

ROOT = Path(__file__).parents[2]
DECK = ["CS2_120", "CS2_182", "CS2_124", "CS2_119", "CS2_125", "CS2_168"] * 5
MATCH = {"decks": [DECK, DECK], "classes": ["mage", "mage"], "unrestricted": True}

# Answers like ``codex exec``: the last legal action, and what it cost.
STAND_IN = """#!/usr/bin/env python3
import json, pathlib, sys
arguments = sys.argv[1:]
answer = pathlib.Path(arguments[arguments.index("--output-last-message") + 1])
request = json.load(sys.stdin)
counter = pathlib.Path(__file__).with_name("calls")
counter.write_text(str(int(counter.read_text() or 0) + 1) if counter.exists() else "1")
mode = pathlib.Path(__file__).with_name("mode").read_text()
if mode == "limit":
    print("You have hit your usage limit")
    sys.exit(1)
disabled = request["position"]["disabled_actions"]
legal = [a["index"] for a in request["position"]["legal_actions"] if a["index"] not in disabled]
choice = 10**6 if mode == "illegal" else legal[-1]
miscopied = mode == "miscopied"
answer.write_text(json.dumps({"request_id": "0" * 64 if miscopied else request["request_id"],
                              "action_index": choice, "reason": "stand-in",
                              "acceptable_actions": [] if miscopied else [choice]}))
print(json.dumps({"type": "thread.started", "thread_id": "t"}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 7}}))
"""


class LlmPlayerTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        root = Path(self.folder.name)
        self.program = root / "stand-in"
        self.program.write_text(STAND_IN)
        self.program.chmod(self.program.stat().st_mode | stat.S_IXUSR)
        self.mode = root / "mode"
        self.mode.write_text("last")
        self.calls = root / "calls"
        self.directory = root / "llm"
        self.env = HearthEnv(ROOT / "data", MATCH, seed=3, history_limit=32)

    def policy(self, **options):
        policy = LlmPolicy(
            self.directory, model="stand-in", executable=str(self.program),
            timeout=30, tag="stage", **options,
        )
        policy.env = self.env
        return policy

    def play(self):
        return play_episode(self.env, [self.policy(), HeuristicPolicy()], MATCH, 21)

    def test_the_answer_is_played_and_a_replay_asks_nothing(self):
        first = self.play()
        self.assertNotIn("error", first)
        mine = [s for s in first["steps"] if s["decision"]["actor_seat"] == 0]
        asked = int(self.calls.read_text())
        choices = [
            s for s in mine
            if len([a for a in s["decision"]["actions"] if a["kind"] != "concede"]) > 1
        ]
        self.assertGreater(asked, 5)
        self.assertEqual(asked, len(choices))
        for step in choices:
            legal = [a["index"] for a in step["decision"]["actions"] if a["kind"] != "concede"]
            self.assertEqual(step["action_index"], legal[-1])
        again = self.play()
        self.assertEqual(int(self.calls.read_text()), asked)
        self.assertEqual(
            [s["action_index"] for s in again["steps"]],
            [s["action_index"] for s in first["steps"]],
        )
        totals = usage(self.directory)["stage"]
        self.assertEqual(totals["calls"], asked)
        self.assertEqual(totals["cached"], asked)
        self.assertEqual(totals.get("forced", 0), 2 * (len(mine) - len(choices)))
        self.assertEqual(totals["input_tokens"], 100 * asked)

    def test_an_answer_that_is_not_legal_is_asked_again_then_ends_the_game(self):
        self.mode.write_text("illegal")
        episode = self.play()
        self.assertIn("error", episode)
        self.assertEqual(int(self.calls.read_text()), 3)
        self.assertFalse(list(self.directory.glob("calls/*/*/label.json")))

    def test_a_miscopied_request_id_does_not_cost_the_game(self):
        self.mode.write_text("miscopied")
        episode = self.play()
        self.assertNotIn("error", episode)
        totals = usage(self.directory)["stage"]
        # One call per decision: the answer is used, not asked for again.
        self.assertEqual(int(self.calls.read_text()), totals["calls"])
        self.assertEqual(totals["input_tokens"], 100 * totals["calls"])
        for step in episode["steps"]:
            if step["decision"]["actor_seat"] == 0:
                legal = [a["index"] for a in step["decision"]["actions"] if a["kind"] != "concede"]
                self.assertEqual(step["action_index"], legal[-1])

    def test_a_spent_allowance_is_not_asked_again(self):
        self.mode.write_text("limit")
        episode = self.play()
        self.assertIn("rate_limited", episode["error"]["message"])
        self.assertEqual(int(self.calls.read_text()), 1)
        self.assertEqual(usage(self.directory)["stage"]["rate_limited"], 1)


if __name__ == "__main__":
    unittest.main()
