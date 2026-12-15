"""Behavior of the experimental policy heads without engine fixtures."""

import copy
import unittest

import torch
from exit_architecture import pick
from exit_architecture_report import turn_table
from exit_heads import ResidualPolicy, SplitPolicy
from torch import nn


class HeadsTest(unittest.TestCase):
    def setUp(self):
        torch.manual_seed(3)
        self.scorer = nn.Sequential(nn.Linear(12, 8), nn.GELU(), nn.Linear(8, 1))
        self.x = torch.randn(3, 4, 12)

    def test_split_equal_initial_and_only_labeled_branch_updates(self):
        m = SplitPolicy(self.scorer, 3)
        self.assertTrue(torch.equal(m(self.x), self.scorer(self.x)))
        m.teacher = torch.tensor([False] * 3)
        m(self.x).sum().backward()
        self.assertTrue(any(p.grad.abs().sum() > 0 for p in m.normal.parameters()))
        self.assertTrue(all(p.grad.abs().sum() == 0 for p in m.special.parameters()))
        self.assertTrue(all(p.grad is None for p in m.gate.parameters()))
        with torch.no_grad(), self.assertRaises(ValueError):
            m(self.x)

    def test_split_inference_uses_predicted_state_gate(self):
        m = SplitPolicy(self.scorer, 3)
        with torch.no_grad():
            for p in m.gate.parameters():
                p.zero_()
            m.special[-1].bias.add_(4)
            v = m(self.x)
            torch.testing.assert_close(v, self.scorer(self.x) + 2)
            # Appending padded actions cannot change any real action.
            padded = torch.cat([self.x, torch.randn(3, 5, 12)], dim=1)
            torch.testing.assert_close(m(padded)[:, :4], v)
            m.force = False
            self.assertTrue(torch.equal(m(self.x), self.scorer(self.x)))
            m.force = True
            self.assertTrue(torch.equal(m(self.x), m.special(self.x)))

    def test_residual_freezes_base_and_starts_at_zero(self):
        base = copy.deepcopy(self.scorer)
        m = ResidualPolicy(self.scorer)
        self.assertTrue(torch.equal(m(self.x), base(self.x)))
        opt = torch.optim.AdamW(m.parameters(), lr=0.01)
        m(self.x).square().sum().backward()
        opt.step()
        self.assertTrue(
            all(not p.requires_grad and p.grad is None for p in m.base.parameters())
        )
        self.assertTrue(torch.equal(m.base(self.x), base(self.x)))
        self.assertFalse(torch.equal(m(self.x), base(self.x)))

    def test_diagnostic_mixing(self):
        m = SplitPolicy(self.scorer, 3)
        with torch.no_grad():
            m.special[-1].bias.add_(4)
            m.gate[-1].weight.zero_()
            m.mixing = "hard"
            for sign, head in ((-1, m.normal), (1, m.special)):
                m.gate[-1].bias.fill_(sign)
                torch.testing.assert_close(m(self.x), head(self.x))
            m.mixing = "equal"
            torch.testing.assert_close(m(self.x), self.scorer(self.x) + 2)

    def test_only_one_head_can_win(self):
        # Three replicas of the same two roots must remain two clusters.
        rows = []
        for i in (0, 1):
            scores = {"initial": [False] * 3}
            for j in range(3):
                for k in ("shared", "residual", "split", "normal", "special"):
                    scores[k + str(j)] = [
                        (k == "normal" and i == 0)
                        or (k in ("special", "split") and i == 1)
                    ] * 3
            rows.append(
                {
                    "scores": scores,
                    "game_seed": i,
                    "first": dict.fromkeys(scores, 0),
                    "gate": {f"split{j}": float(i) for j in range(3)},
                }
            )
        data = turn_table(rows)
        self.assertEqual(data["gate"]["normal_only"]["passed"], 0)
        self.assertEqual(data["gate"]["special_only"]["passed"], 3)
        self.assertEqual(data["gate"]["auc"], 1)
        self.assertEqual(data["scores"]["split"]["initial"]["clusters"], 2)

    def test_pick_replica_zero_using_all_runs(self):
        scores = {
            k + str(i): [k == "shared" or (k == "residual" and i != 0)] * 3
            for k in ("shared", "split", "residual")
            for i in range(3)
        }
        name, stats = pick([{"scores": scores}])
        self.assertEqual((name, stats["residual"]), ("residual0", [0, 1, 1]))


if __name__ == "__main__":
    unittest.main()
