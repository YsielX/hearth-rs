from __future__ import annotations

import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

import torch
from hearth_env import HearthEnv
from hearth_env.training.catalog import CardCatalog
from hearth_env.training.checkpoint import load_checkpoint, save_checkpoint
from hearth_env.training.config import ModelConfig
from hearth_env.training.model import HearthQNetwork
from hearth_env.training.tactics import FIXTURES, cases, position
from hearth_env.training.tensorize import Tensorizer, collate, tensor_schema_version
from hearth_env.training.turn_memory import encode_trace


class TurnTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        torch.set_num_threads(1)
        cls.case = cases(FIXTURES / "combos.jsonl")[0]
        cls.match = cls.case["match_config"]
        cls.env = HearthEnv(
            Path(__file__).parents[2] / "data", cls.match, history_limit=None
        )
        cls.cat = CardCatalog.build(cls.env.card_catalog, cls.env.pack_hash)

    def setUp(self):
        torch.manual_seed(41)
        position(self.env, self.case)
        self.d = self.env.decision

    def model(self):
        return HearthQNetwork(
            self.cat,
            ModelConfig(
                allow_concede=False,
                hidden_dim=32,
                dropout=0,
                sequence_head=True,
                transformer_layers=1,
            ),
        ).eval()

    def encode(self, m):
        return Tensorizer(self.cat, m.config).encode(self.d, self.match["decks"][0])

    def test_upgrade_exact_and_checkpoint_roundtrip(self):
        m = self.model()
        with torch.no_grad():
            before = m.policy_value(collate([self.encode(m)]))
            m.enable_turn_memory(3)
            m.eval()
            b = collate([self.encode(m)])
            self.assertEqual(tensor_schema_version(m.config), 7)
            scores, value, aux = m.evaluate(b, clocks=True)
            self.assertTrue(torch.equal(before[0], scores))
            self.assertTrue(torch.equal(before[1], value))
            self.assertEqual(
                [
                    aux[k].shape[-1]
                    for k in ("attack_time", "survival_time", "outcome_time")
                ],
                [4, 4, 7],
            )
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "model.pt"
                save_checkpoint(path, m, self.cat)
                loaded, _ = load_checkpoint(path, self.cat, strict_pack=True)
                self.assertTrue(torch.equal(scores, loaded.eval().policy_value(b)[0]))

    def test_global_trace_preserves_old_actions_and_rejects_truncated_views(self):
        o = deepcopy(self.d["observation"])
        records = o["history"]["events"]
        old = {
            "turn": 1,
            "event": {
                "kind": "card_played",
                "player": "opponent",
                "entities": [{"card_id": "CS2_029"}],
            },
        }
        records[:0] = [old] + [{"turn": 2, "event": {"kind": "attack"}}] * 128
        t = encode_trace(o, self.cat)
        self.assertGreater(len(t["trace_kinds"]), 128)
        self.assertEqual(t["trace_cards"][0, 0], self.cat.index("CS2_029"))
        self.assertEqual(t["trace_numeric"][0, 0], -1)
        o["history"]["has_earlier_events"] = True
        with self.assertRaisesRegex(ValueError, "untruncated"):
            encode_trace(o, self.cat)
        # An independent deal of hidden faces must leave the acting side's
        # ordered public history unchanged.
        original = encode_trace(self.d["observation"], self.cat)
        fork = encode_trace(self.env.fork(15).decision["observation"], self.cat)
        for key in original:
            self.assertTrue(torch.equal(original[key], fork[key]))

    def test_padding_is_inert_and_long_history_can_move_the_policy(self):
        m = self.model()
        m.enable_turn_memory(3)
        torch.nn.init.eye_(m.turn_memory.out.weight)
        m.eval()
        a = self.encode(m)
        before = a["trace_kinds"].numel()
        long = deepcopy(a)
        for k, v in long.items():
            if k.startswith("trace_"):
                long[k] = torch.cat((v, v))
        self.assertEqual(collate([a, long])["trace_kinds"].shape[1], 2 * before)
        with torch.no_grad():
            self.assertTrue(
                torch.allclose(m(collate([a]))[0], m(collate([a, long]))[0], atol=1e-5)
            )
            self.assertFalse(torch.equal(m(collate([a]))[0], m(collate([long]))[0]))
