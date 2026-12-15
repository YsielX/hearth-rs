import functools
import operator
import random
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import Mock, patch

import torch
from hearth_env import HearthEnv
from hearth_env.training.catalog import CardCatalog
from hearth_env.training.combo_curriculum import (
    Options,
    compare,
    digest,
    laboratory,
    normal_task,
    replay,
)
from hearth_env.training.combo_study import check_label, fit_world
from hearth_env.training.exploration import (
    ACTION,
    HORIZON,
    STATE,
    Dynamics,
    Sketch,
    offer_groups,
    transitions,
)


class CurriculumTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        torch.set_num_threads(1)
        cls.deck = ["CS2_172", "CS2_120", "CS2_024", "CS2_029", "CS2_182"] * 6
        cls.match = {
            "decks": [cls.deck, cls.deck],
            "hero_powers": ["HERO_08bp"] * 2,
            "classes": ["mage"] * 2,
            "unrestricted": True,
        }
        cls.env = HearthEnv(
            Path(__file__).parents[2] / "data", cls.match, history_limit=96
        )
        cls.sketch = Sketch(CardCatalog.build(cls.env.card_catalog, cls.env.pack_hash))

    def setUp(self):
        torch.manual_seed(9)
        self.world = Dynamics()
        d = self.env.reset(seed=7)
        self.prefix = []
        while d["observation"]["phase"] == "mulligan":
            self.prefix.append(0)
            d = self.env.step(0)["next"]

    def test_complete_pool_without_multiplying_copies_or_changing_parent(self):
        d = self.env.decision
        player = d["observation"]["self_player"]
        groups = offer_groups(d, self.deck, random.Random(4))
        cards = [self.sketch.faces(d)[i] for i in player["hand"]]
        for offer in groups:
            lab = self.env.experiment(11, offer, 8)
            view = lab.decision["observation"]["self_player"]
            self.assertLessEqual(len(view["hand"]), 10)
            self.assertEqual(view["deck_size"], player["deck_size"] - len(offer))
            self.assertEqual(view["mana"], player["mana"] + 8)
            self.assertEqual(view["max_mana"], player["max_mana"])
            faces = self.sketch.faces(lab.decision)
            self.assertEqual(
                Counter(faces[i] for i in view["hand"]), Counter(cards + offer)
            )
            for branch in (lab, lab.fork(4)):
                with self.assertRaisesRegex(RuntimeError, "experimental"):
                    branch.replay()
            lab.reset(seed=7)
            self.assertTrue(lab.replay())
        self.assertEqual(
            Counter(cards + functools.reduce(operator.iadd, groups, [])),
            Counter(self.deck),
        )
        self.assertEqual(digest(d), digest(self.env.decision))
        self.assertEqual(digest(d), digest(self.env.fork(13).decision))

    def test_invalid_offers_fail_on_the_fork(self):
        parent = digest(self.env.decision)
        for cards, extra in [(["EX1_116"], 0), (self.deck[:10], 0), ([], 31)]:
            with self.assertRaisesRegex(RuntimeError, "invalid experimental"):
                self.env.experiment(12, cards, extra)
            self.assertEqual(parent, digest(self.env.decision))
        self.env.reset(seed=7)
        with self.assertRaises(RuntimeError):
            self.env.experiment(12, [], 2)

    def test_archive_replays_refills_and_trains_dynamics_only(self):
        opt = Options()
        row = laboratory(
            self.env, self.sketch, self.world, random.Random(9), self.match, opt
        )
        self.assertNotIn("label", row)
        self.assertGreater(row["refills"], 0)
        recipe = next(
            rec
            for _, rec in row["starts"]
            if any(isinstance(s, tuple) for s in rec["prefix"])
        )
        again = laboratory(
            self.env,
            self.sketch,
            self.world,
            random.Random(19),
            self.match,
            opt,
            recipe,
        )
        self.assertTrue(again["revisited"])
        with self.assertRaisesRegex(ValueError, "archive replay mismatch"):
            laboratory(
                self.env,
                self.sketch,
                self.world,
                random.Random(19),
                self.match,
                opt,
                {**recipe, "hash": "wrong"},
            )
        old = next(self.world.parameters()).detach().clone()
        optimizer = torch.optim.AdamW(self.world.parameters(), lr=1e-3)
        memory, stats = fit_world(self.world, optimizer, [row, again], {}, 2)
        self.assertEqual(stats["examples"], stats["lab_examples"])
        self.assertEqual(list(memory), ["lab"])
        self.assertFalse(torch.equal(old, next(self.world.parameters())))

    def test_multistep_targets_are_changes_from_the_corresponding_start(self):
        history = [
            (torch.full((STATE,), float(i)), torch.ones(ACTION)) for i in range(1, 7)
        ]
        rows = list(transitions(history[:-1], *history[-1], torch.full((STATE,), 7.0)))
        self.assertEqual(len(rows), HORIZON)
        for j, (x, y) in enumerate(rows):
            self.assertEqual(x.shape, (STATE + ACTION * HORIZON,))
            self.assertTrue((y == HORIZON - j).all())
            self.assertEqual(x[STATE:].sum(), ACTION * (HORIZON - j))

    @patch("hearth_env.training.combo_curriculum.play_out")
    def test_only_robust_paired_terminal_preferences_pass(self, play):
        def paired(seq):
            play.side_effect = [None if v is None else (v, True) for v in seq]
            return compare(self.env, None, self.match, 1, 0, [11, 12, 13])

        for seq in [[None], [1, 1, 1, 1], [1, -1, -1, 1], [1, -1, 1, 1, 1, 1]]:
            self.assertIsNone(paired(seq))
        self.assertEqual(paired([1, -1, 1, 1, 1, -1])["move"], 1)
        self.assertEqual(paired([-1, 1, 1, 1, -1, 1])["move"], 0)

    @patch("hearth_env.training.combo_curriculum.compare")
    def test_reverse_labels_replay_legally_and_fail_closed(self, paired):
        d = self.env.decision
        while len(d["actions"]) <= 2:
            idx = next(a["index"] for a in d["actions"] if a["kind"] == "end_turn")
            self.prefix.append(idx)
            d = self.env.step(idx)["next"]
        baseline = next(a["index"] for a in d["actions"] if a["kind"] == "end_turn")
        move = next(
            a["index"] for a in d["actions"] if a["kind"] not in ("concede", "end_turn")
        )
        actor = Mock()
        actor.choose.return_value = baseline
        paired.return_value = {
            "move": move,
            "baseline": baseline,
            "outcomes": {move: [1, 1, 1], baseline: [-1, -1, 1]},
            "immediate": False,
            "validation": [11, 12, 13],
        }
        recipe = {
            "seed": 7,
            "match": self.match,
            "prefix": self.prefix,
            "moves": [move],
            "floor": len(self.prefix),
            "anchor": len(self.prefix) + 1,
        }
        result = normal_task(
            self.env,
            actor,
            self.sketch,
            self.world,
            None,
            random.Random(1),
            self.match,
            Options(),
            recipe,
        )
        item = result["label"]
        self.assertTrue(item["prior_turn"])
        allowed = {tuple(self.deck)}
        check_label(self.env, item, allowed)
        with self.assertRaisesRegex(ValueError, "non-training"):
            check_label(self.env, item, set())
        with self.assertRaisesRegex(ValueError, "unverified"):
            check_label(self.env, {**item, "validation": [11, 11, 13]}, allowed)
        replay(self.env, self.match, 7, self.prefix)
        fake = self.env.experiment(3, [], 9).decision
        with self.assertRaisesRegex(ValueError, "normally reachable"):
            check_label(
                self.env, {**item, "decision": fake, "hash": digest(fake)}, allowed
            )
