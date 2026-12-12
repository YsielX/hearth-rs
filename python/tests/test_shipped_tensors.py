from pathlib import Path
import gzip
import json
import tempfile
import unittest

import torch

from hearth_env import HearthEnv
from hearth_env.training.catalog import CardCatalog
from hearth_env.training.config import ModelConfig, TrainConfig
from hearth_env.training.model import HearthQNetwork
from hearth_env.training.policies import HeuristicPolicy, ModelPolicy
from hearth_env.training.ppo import build_ppo_experiences
from hearth_env.training.rollout import play_episode
from hearth_env.training.tensorize import Tensorizer
from hearth_env.training.trajectory import write_episodes

ROOT = Path(__file__).parents[2]


class ShippedTensorsTest(unittest.TestCase):
    """A rollout worker's tensors, handed to the learner in place of a second encoding."""

    @classmethod
    def setUpClass(cls):
        torch.set_num_threads(1)
        torch.manual_seed(11)
        deck = ["CS2_120", "CS2_182", "CS2_124", "CS2_119", "CS2_125", "CS2_168"] * 5
        cls.match = {
            "decks": [deck, deck],
            "classes": ["mage", "mage"],
            "unrestricted": True,
        }
        cls.env = HearthEnv(ROOT / "data", cls.match, seed=3, history_limit=32)
        cls.catalog = CardCatalog.build(cls.env.card_catalog, cls.env.pack_hash)
        config = ModelConfig(
            architecture_version=3, hidden_dim=32, transformer_layers=1, attention_heads=2,
            allow_concede=False, hidden_cards=True,
        )
        cls.model = HearthQNetwork(cls.catalog, config)
        cls.tensorizer = Tensorizer(cls.catalog, config)

    def play(self, keep):
        policy = ModelPolicy(self.model, self.tensorizer, device="cpu", sample=True, seed=5)
        policy.keep_encoding = keep
        return play_episode(self.env, [policy, HeuristicPolicy()], self.match, 21)

    def test_a_packed_decision_unpacks_to_the_tensors_it_was_made_from(self):
        decision = self.env.reset(seed=4, match_config=self.match)
        encoded = self.tensorizer.encode(decision, self.match["decks"][0])
        restored = self.tensorizer.unpack(self.tensorizer.pack(encoded))
        self.assertEqual(set(restored), set(encoded))
        for key, value in encoded.items():
            self.assertEqual(restored[key].dtype, value.dtype, key)
            self.assertTrue(torch.equal(restored[key], value), key)

    def test_tensors_of_another_encoding_are_not_accepted(self):
        decision = self.env.reset(seed=4, match_config=self.match)
        packed = self.tensorizer.pack(self.tensorizer.encode(decision, self.match["decks"][0]))
        other = Tensorizer(
            self.catalog,
            ModelConfig(
                architecture_version=3, hidden_dim=32, transformer_layers=1,
                attention_heads=2, allow_concede=False,
            ),
        )
        self.assertIsNone(other.unpack(packed))

    def test_only_a_seat_asked_to_keeps_its_tensors(self):
        kept, plain = self.play(True), self.play(False)
        mine = [step for step in kept["steps"] if "behavior" in step]
        self.assertTrue(mine)
        self.assertTrue(all("encoding" in step for step in mine))
        self.assertFalse(any("encoding" in step for step in kept["steps"] if "behavior" not in step))
        self.assertFalse(any("encoding" in step for step in plain["steps"]))

    def test_the_learner_builds_the_same_experiences_from_shipped_tensors(self):
        kept, plain = self.play(True), self.play(False)
        config = TrainConfig(seed=0, device="cpu", amp=False, batch_size=16, hidden_coefficient=0.25)
        calls = []
        encode = self.tensorizer.encode
        self.tensorizer.encode = lambda *a, **k: calls.append(1) or encode(*a, **k)
        try:
            shipped = build_ppo_experiences([(kept, {0})], self.model, self.tensorizer, config, device="cpu")
            self.assertEqual(calls, [])
            rebuilt = build_ppo_experiences([(plain, {0})], self.model, self.tensorizer, config, device="cpu")
            self.assertEqual(len(calls), len(rebuilt))
        finally:
            del self.tensorizer.encode
        self.assertEqual(len(shipped), len(rebuilt))
        for a, b in zip(shipped, rebuilt, strict=True):
            self.assertEqual(
                (a.action_index, a.old_log_probability, a.old_value, a.advantage, a.return_value),
                (b.action_index, b.old_log_probability, b.old_value, b.advantage, b.return_value),
            )
            for key, value in b.encoding[1].items():
                self.assertTrue(torch.equal(a.encoding[1][key], value), key)

    def test_a_file_of_games_never_holds_the_tensors(self):
        kept = self.play(True)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "games.jsonl.gz"
            write_episodes(path, [kept], append=False)
            with gzip.open(path, "rt") as stored:
                episode = json.loads(stored.readline())
        self.assertEqual(len(episode["steps"]), len(kept["steps"]))
        self.assertFalse(any("encoding" in step for step in episode["steps"]))
        # The game in memory still has them for the learner.
        self.assertTrue(any("encoding" in step for step in kept["steps"]))


if __name__ == "__main__":
    unittest.main()
