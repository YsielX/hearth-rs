import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from hearth_env.training.adaptive import evaluate
from hearth_env.training.card_audit import summarize_cards
from hearth_env.training.trajectory import read_episodes, stream_samples


class CardAuditTest(unittest.TestCase):
    def episode(self):
        entity = {"entity": 1, "card_id": "new", "controller": "self_player", "area": "hand"}
        play = {"kind": "play_card", "sources": [1]}
        decision = {"actor_seat": 0, "observation": {"turn": 3, "entities": [entity]},
                    "actions": [{"kind": "end_turn"}, play, {**play, "kind": "play_card_at"}]}
        one = {"decision": decision, "action_index": 0}
        two = deepcopy(one)
        two["action_index"] = 2
        three = deepcopy(one)
        three["decision"]["observation"]["turn"] = 5
        three["decision"]["observation"]["entities"][0]["area"] = "board"
        three["decision"]["actions"] = [{"kind": "attack", "sources": [1], "target": 2}]
        other = deepcopy(two)
        other["decision"]["actor_seat"] = 1
        return {"seed": 7, "split": "validation", "evaluation_seats": [0],
                "pack_hash": "pack", "engine_build": "engine",
                "match_config": {"decks": [["new"], ["old"]], "classes": ["mage", "mage"]},
                "steps": [one, two, three, other], "rewards": [1, -1],
                "terminated": True, "truncated": False}

    def test_card_opportunities_deduplicate_legal_actions_and_steps_per_turn(self):
        result = summarize_cards([self.episode()], ["new", "absent"])
        card = result["cards"]["new"]
        for field in ("games_in_deck", "games_seen_in_hand", "playable_turns", "turns_played",
                      "attackable_turns", "turns_attacked", "plays", "attacks"):
            self.assertEqual(card[field], 1, field)
        self.assertEqual(card["cases"][0]["step_index"], 1)
        self.assertEqual(result["cards"]["absent"]["plays"], 0)
        with self.assertRaisesRegex(ValueError, "explicitly marked"):
            summarize_cards([{**self.episode(), "split": "train"}], ["new"])

    def test_recorded_evaluation_cannot_be_read_as_training(self):
        episode = self.episode()

        class Collector:
            def collect(self, jobs):
                return [{**deepcopy(episode), "match_config": job.match_config} for job in jobs]

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "episodes.jsonl.gz"
            result = evaluate(Collector(), None, "model.pt", [episode["match_config"]], 7, episode_path=path)
            self.assertTrue(result["valid"])
            rows = list(read_episodes([path]))
            self.assertEqual([x["evaluation_seats"] for x in rows], [[0], [1], [0], [1]])
            self.assertTrue(all(x["held_out_evaluation"] and not x["training_seats"] for x in rows))
            with self.assertRaisesRegex(ValueError, "evaluation-only"):
                list(stream_samples([path]))
            samples = list(stream_samples([path], for_evaluation=True,
                                          expected_pack_hash="pack", expected_engine_build="engine"))
            self.assertEqual(len(samples), 16)


if __name__ == "__main__":
    unittest.main()
