import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from hearth_env import HearthEnv
from hearth_env.training.decks import Deck
from hearth_env.training.model_duel import (
    CodexDecider, allowed_actions, digest, instructions, paired_jobs,
    parse_events, play_game, summarize, validate, write_json,
)

ROOT = Path(__file__).parents[2]


class ModelDuelTests(unittest.TestCase):
    def setUp(self):
        self.one = Deck("a", "mage", ("CS2_120",) * 30, "HERO_08bp", True)
        self.two = Deck("b", "warrior", ("CS2_182",) * 30, "HERO_01bp", True)
        self.jobs = paired_jobs(self.one, self.two, 0, 17)
        self.env = HearthEnv(ROOT / "data", self.jobs[0]["match_config"], seed=17)

    def test_crossover_balances_deck_and_seat(self):
        assignments = [(j["a_seat"], j["deck_names"][j["a_seat"]]) for j in self.jobs]
        self.assertEqual(set(assignments), {(0, "a"), (0, "b"), (1, "a"), (1, "b")})
        self.assertEqual({j["seed"] for j in self.jobs}, {17})

    def test_invalid_or_other_position_answer_is_rejected(self):
        request = self.env.teacher_request()
        action = allowed_actions(request)[0]
        self.assertEqual(validate(request, {"request_id": request["request_id"], "action_index": action}), action)
        for answer in ({"request_id": "wrong", "action_index": action},
                       {"request_id": request["request_id"], "action_index": 999999}):
            with self.assertRaises(ValueError):
                validate(request, answer)

    def test_cached_decision_is_bound_to_model_and_exact_request(self):
        request = self.env.teacher_request()
        with tempfile.TemporaryDirectory() as tmp:
            model, effort = "gpt-6.1-terra", "medium"
            row = {"identity": digest([request, model, effort, instructions()]),
                   "answer": {"request_id": request["request_id"], "action_index": allowed_actions(request)[0]}}
            write_json(Path(tmp) / "decision.json", row)
            with patch("subprocess.Popen", side_effect=AssertionError("must not call model")):
                self.assertEqual(CodexDecider(model, effort).choose(request, tmp), row)
                with self.assertRaisesRegex(ValueError, "identity"):
                    CodexDecider("gpt-6-luna", effort).choose(request, tmp)

    def test_tool_use_is_detected_even_after_completed_turn(self):
        events = [{"type": "thread.started", "thread_id": "id"},
                  {"type": "item.completed", "item": {"type": "command_execution"}},
                  {"type": "turn.completed", "usage": {"input_tokens": 23}}]
        usage, completed, tools, identity, _ = parse_events("\n".join(map(json.dumps, events)))
        self.assertTrue(completed and tools)
        self.assertEqual(usage["input_tokens"], 23)
        self.assertEqual(identity, "id")

    def test_incomplete_games_are_not_draws_and_ci_uses_complete_groups(self):
        manifest = {"model_a": "a", "model_b": "b", "games": list(range(8))}
        rows = [{"id": i, "group": i // 4, "status": "complete", "a_score": 1} for i in range(6)]
        rows.append({"id": 6, "group": 1, "status": "incomplete"})
        result = summarize(manifest, rows)
        self.assertEqual(result["completed_games"], 6)
        self.assertEqual(result["draws"], 0)
        self.assertEqual(result["a_win_rate"], 1)
        self.assertEqual(result["complete_groups"], 1)
        self.assertIsNone(result["paired_a_score_ci95"])

    def test_runner_completes_real_engine_game_and_does_not_replay_finished_game(self):
        manifest = {"data": str(ROOT / "data"), "engine_build": self.env.engine_build,
                    "pack_hash": self.env.pack_hash, "max_steps": 1000, "history_limit": None,
                    "model_a": "a", "model_b": "b", "effort_a": "medium", "effort_b": "medium"}

        def end_turn(client, request, directory):
            actions = request["position"]["legal_actions"]
            action = next((a["index"] for a in actions if a["kind"] == "end_turn"), allowed_actions(request)[0])
            return {"answer": {"request_id": request["request_id"], "action_index": action}}

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(CodexDecider, "choose", end_turn):
                result = play_game(Path(tmp), manifest, self.jobs[0], 1, threading.Event())
            self.assertEqual(result["status"], "complete", result)
            self.assertIn(result["a_score"], (0, .5, 1))
            with patch.object(CodexDecider, "choose", side_effect=AssertionError("already complete")):
                self.assertEqual(play_game(Path(tmp), manifest, self.jobs[0], 1, threading.Event()), result)


if __name__ == "__main__":
    unittest.main()
