import json
import tempfile
import unittest
from pathlib import Path

import torch
from hearth_env import HearthEnv
from hearth_env.training.catalog import CardCatalog
from hearth_env.training.config import ModelConfig
from hearth_env.training.decks import Deck
from hearth_env.training.manifests import deck_fingerprint, write_deck_split
from hearth_env.training.model import HearthQNetwork
from hearth_env.training.policies import ModelPolicy
from hearth_env.training.sequence import SequencePolicy
from hearth_env.training.tactics import FIXTURES, cases, play, position
from hearth_env.training.tensorize import Tensorizer

ROOT = Path(__file__).parents[2]


class SequenceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        torch.set_num_threads(1)
        cls.rows = cases(FIXTURES / "combos.jsonl")
        cls.env = HearthEnv(
            ROOT / "data", cls.rows[0]["match_config"], history_limit=96
        )
        cls.catalog = CardCatalog.build(cls.env.card_catalog, cls.env.pack_hash)

    def student(self):
        torch.manual_seed(73)
        config = ModelConfig(
            allow_concede=False, hidden_dim=32, transformer_layers=1, dropout=0
        )
        model = HearthQNetwork(self.catalog, config)
        return ModelPolicy(
            model.eval(), Tensorizer(self.catalog, model.config), device="cpu"
        )

    def test_replay_witnesses_and_both_faceless_attack_orders(self):
        self.assertEqual(len(self.rows), 64)
        extra = cases(FIXTURES / "faceless.jsonl")
        self.assertEqual(len(extra), 2)
        for case in self.rows + extra:
            won, actions, _ = play(self.env, case)
            self.assertTrue(won, (case["scenario"], case["seed"]))
            self.assertEqual(actions, case["solution"])

    def test_search_scores_prefixes_and_leaves_parent_untouched(self):
        row = self.rows[0]
        position(self.env, row)
        before = self.env.decision
        policy = SequencePolicy(self.student(), samples=2, candidates=24, seed=12)
        policy.env = self.env
        _, labels = policy.search(before, row["match_config"]["decks"][0], labels=True)
        self.assertEqual(self.env.decision, before)
        self.assertGreaterEqual(len(labels), 3)
        self.assertLessEqual(policy.last_lookahead["proposal_steps"], policy.budget)
        for record in labels:
            self.assertEqual(self.env.decision, record["decision"])
            self.assertEqual(record["outcomes"][record["choice"]], [1.0, 1.0])
            for index, scores in record["outcomes"].items():
                self.assertEqual(len(scores), 2)
                self.assertNotEqual(
                    record["decision"]["actions"][index]["kind"], "concede"
                )
            result = self.env.step(record["choice"])
        self.assertEqual(result["rewards"][0], 1)
        self.assertIsNone(result["next"])

    def test_discard_plan_when_observation_differs(self):
        row = self.rows[0]
        position(self.env, row)
        policy = SequencePolicy(self.student(), width=1, depth=1, budget=3)
        policy.env = self.env
        decision = self.env.decision
        changed = {**decision, "observation": {**decision["observation"], "turn": -1}}
        policy.plan = [(changed, -1)]
        self.assertGreaterEqual(
            policy.choose(decision, row["match_config"]["decks"][0]), 0
        )
        self.assertEqual(policy.last_lookahead["proposal_steps"], 3)

    def test_prior_train_keeps_similar_lists_together(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for i in range(5):
                path = Path(tmp) / f"{i}.json"
                deck = self.rows[i * 13]["match_config"]["decks"][0]
                path.write_text(
                    json.dumps(
                        {
                            "class": "mage",
                            "cards": deck,
                            "unrestricted": True,
                            "source_cards": [{"name": str(max(i, 1)), "count": 30}],
                        }
                    )
                )
                paths.append(path)
            prior = frozenset([deck_fingerprint(Deck.from_file(paths[0]))])
            result = write_deck_split(
                paths, tmp, self.catalog, seed=1, prior_train=prior
            )
            trained = {item["path"] for item in result["splits"]["train"]}
            self.assertTrue(set(map(str, paths[:2])) <= trained)
