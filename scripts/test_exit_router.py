"""Tests for the offline selector, including the two-seat rollout boundary."""

import unittest
from unittest.mock import patch

import exit_router as er
import exit_router_study as study
import numpy as np
import torch


def view(seat, turn):
    return {"actor_seat": seat, "observation": {"turn": turn}, "actions": []}


class Branch:
    def __init__(self):
        self.decision = view(1, 3)
        self.actions = []

    def step(self, move):
        self.actions.append(move)
        self.decision = [view(1, 3), view(0, 4), view(1, 5), None][
            len(self.actions) - 1
        ]
        rewards = [-1, 1] if self.actions[0] == 1 else [1, -1]
        return {"next": self.decision, "rewards": rewards, "truncated": False}


class Fork:
    decision = view(1, 3)

    def __init__(self):
        self.logs = []

    def fork(self, seed):
        new = Branch()
        self.logs.append((seed, new.actions))
        return new


class RouterTests(unittest.TestCase):
    def test_paired_intervention_ends_before_opponent_and_next_turn(self):
        env = Fork()

        def policies(ds, _config):
            return torch.eye(2).repeat(len(ds), 1, 1), None, None

        with patch.object(er, "evaluate", policies):
            r = er.outcomes(env, {}, [11, 12], [0, 1])
        self.assertEqual(
            env.logs, [(i, [a, a, 0, 0]) for i in (11, 12) for a in (0, 1)]
        )
        self.assertEqual(r["scores"], [0.0, 1.0, 0.0, 1.0])
        self.assertFalse(any(r["wins_now"]))

    def test_no_decision_until_disagreement_and_persist_within_turn(self):
        same = ([3, 3], 3, True, True)
        a = ([1, 2], 4, False, True)
        b = ([1, 2], 4, True, False)
        self.assertEqual(study.route("learned", 5, None, same), (3, None))
        choice, lock = study.route("learned", 5, None, a)
        self.assertEqual(choice, 2)
        self.assertEqual(study.route("learned", 5, lock, b), (2, lock))
        self.assertEqual(study.route("learned", 7, lock, b), (1, (7, 0)))
        self.assertEqual(study.route("soft", 5, None, a), (4, None))
        self.assertEqual(study.route("old", 5, None, a), (1, (5, 0)))

    def test_ties_and_features(self):
        x = np.zeros((6, 270))
        x[:, 0] = np.arange(6)
        x[:, 10] = x[:, 0]
        y = np.array([-1.0, -1.0, 0.0, 0.0, 1.0, 1.0])
        for kind in study.FEATURES:
            fit = study.fit(x, y, kind, 0.001)
            np.testing.assert_array_equal(study.decision(fit, x), x[:, 0] > 2.5)
            tie = study.fit(x, np.zeros(6), kind, 0.001)
            self.assertFalse(study.decision(tie, x).any())
        x[:, 10] = 0
        f = study.fit(x, y, "state", 0.01)
        self.assertFalse(study.decision(f, x).any())

    def test_resample_and_reject_leakage(self):
        a = {"seeds": {11}, "world_ids": set(er.worlds(101, 2, 1))}
        b = {"seeds": {12}, "world_ids": set(er.worlds(226, 2, 1))}
        self.assertEqual(len(b["world_ids"]), 4)
        study.validate_splits([a, b])
        for key, value in a.items():
            with self.assertRaises(ValueError):
                study.validate_splits([a, {**b, key: value}])

    def test_no_hindsight_credit_for_reversed_worlds(self):
        scores = np.array([[[0.0, 1.0], [0.0, 1.0], [1.0, 0.0], [1.0, 0.0]]])
        result = study.stability(
            {"scores": scores, "ids": [1], "y": np.zeros(1)}, "normal"
        )
        self.assertEqual(result["same_sign"], 0)
        self.assertEqual(result["opposite_half_vs_normal"]["difference"], -0.5)


if __name__ == "__main__":
    unittest.main()
