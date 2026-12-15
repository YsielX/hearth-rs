from __future__ import annotations

import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from random import Random
from unittest.mock import Mock

import torch
from hearth_env import HearthEnv
from hearth_env.training.catalog import CardCatalog
from hearth_env.training.checkpoint import load_checkpoint, save_checkpoint
from hearth_env.training.config import ModelConfig
from hearth_env.training.decks import Deck
from hearth_env.training.exit_study import check_games, jobs
from hearth_env.training.model import HearthQNetwork
from hearth_env.training.tactics import FIXTURES, cases, position
from hearth_env.training.tensorize import Tensorizer, collate, tensor_schema_version
from hearth_env.training.turn_expert import (
    Line,
    clock,
    common_steps,
    complete,
    outcome_time,
    select,
)
from hearth_env.training.turn_learning import extract, learn, make_optimizer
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

    def test_verified_win_beats_an_eventual_win_and_incomplete_plans_do_not(self):
        def group(vals, now=False):
            return [Line(None, (), score=v, won_now=now and v == 1) for v in vals]

        later = group([1, 1, 1])
        direct = group([1, 1, 1], True)
        self.assertEqual(select([later, direct]), (1, True))
        self.assertEqual(select([later, group([1, 1, -1], True)]), (None, False))
        self.assertEqual(select([group([0] * 3), group([0.4] * 3)]), (1, False))
        a, b = direct[:2]
        a.trace = [("root", 1, 2, None), ("drawA", 3, 4, None)]
        b.trace = [("root", 1, 2, None), ("drawB", 3, 4, None)]
        self.assertEqual(list(common_steps([a, b])), a.trace[:1])
        with self.assertRaisesRegex(ValueError, "unverified turn win"):
            extract(
                {},
                {
                    "immediate": True,
                    "best": 0,
                    "steps": [],
                    "turn_wins": [1],
                    "seeds": [1, 2, 3],
                    "scores": [[1, 1, 1]],
                },
            )

    def test_after_a_mismatch_never_reuse_the_proposed_action(self):
        actor = Mock()

        def forward(items):
            scores = torch.zeros((len(items), max(len(d["actions"]) for d, _ in items)))
            for i, (d, _) in enumerate(items):
                for a in d["actions"]:
                    if a["kind"] == "end_turn":
                        scores[i, a["index"]] = 1
            return scores, torch.zeros(len(items))

        actor._forward.side_effect = forward
        line = Line(self.env.fork(12), (("wrong", 9999), ("wrong", 9999)))
        self.assertTrue(
            complete([line], actor, self.match, 0, self.d["observation"]["turn"])
        )
        self.assertTrue(line.diverged)
        self.assertEqual(len(line.trace), 1)
        self.assertEqual(self.d["actions"][line.trace[0][1]]["kind"], "end_turn")
        self.assertEqual(self.env.decision, self.d)
        self.assertFalse(
            complete(
                [Line(self.env.fork(12), ())],
                actor,
                self.match,
                0,
                self.d["observation"]["turn"],
                max_actions=1,
            )
        )

    def test_clocks_count_only_attackers_turns_and_ignore_truncation(self):
        actor = Mock()
        actor.choose.side_effect = self.case["solution"]
        self.assertEqual(clock(self.env.fork(7), actor, self.match, 0, 3), 1)
        self.assertEqual(clock(self.env.fork(8), actor, self.match, 1, 3, limit=1), -1)
        turns = [(0, 2), (1, 3), (0, 4), (1, 5)]
        self.assertEqual(outcome_time(turns, 0, 1, 3), 2)
        self.assertEqual(outcome_time(turns, 0, -1, 3), 5)
        self.assertEqual(outcome_time(turns, 0, -1, 1), 0)
        self.assertEqual(outcome_time(turns, 0, 0, 3), 0)

    def test_optimizer_reaches_memory_and_clocks_without_changing_anchor(self):
        model = self.model()
        model.enable_turn_memory(3)
        anchor = deepcopy(model).eval().requires_grad_(False)
        t = Tensorizer(self.cat, model.config)
        sample = t.pack(self.encode(model))
        opt = make_optimizer(model)
        rec = {
            "inputs": [sample],
            "moves": [self.case["solution"][0]],
            "clocks": [1, 3, 5],
            "q": 1.0,
            "changed": True,
            "win": True,
            "value": -1.0,
        }
        for _ in range(2):
            stats = learn(model, anchor, opt, t, [rec])
            self.assertGreater(stats["total"], 0)
        self.assertTrue(all(p.grad is None for p in anchor.parameters()))
        for n in (
            "action_scorer.0.weight",
            "turn_memory.encoder.linear1.weight",
            "history_numeric.weight",
            "clocks.0.0.weight",
            "clocks.1.0.weight",
            "clocks.2.0.weight",
        ):
            self.assertFalse(
                torch.equal(model.state_dict()[n], anchor.state_dict()[n]), n
            )

    def test_focus_and_revisit_only_draw_training_decks(self):
        decks = [
            Deck(str(i), "mage", tuple([c] * 30), "HERO_08bp")
            for i, c in enumerate(("CS2_029", "CS2_031", "CS2_024"))
        ]
        tasks = jobs(
            "model", Random(12), 8, decks, ["a", "b", "c"], [decks[0]], [2], None
        )
        for _, key, match, mode, seat, _ in tasks:
            if mode == "focus":
                self.assertEqual(tuple(match["decks"][seat]), decks[0].cards)
            if mode == "reserve":
                self.assertEqual(tuple(match["decks"][seat]), decks[2].cards)
        with self.assertRaisesRegex(ValueError, "non-training"):
            check_games([{"key": tasks[0][1], "match": tasks[0][2]}], tasks[:1], {}, [])
