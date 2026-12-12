from pathlib import Path
import unittest

import torch

from hearth_env import HearthEnv
from hearth_env.training.catalog import CardCatalog
from hearth_env.training.config import ModelConfig
from hearth_env.training.lookahead import BOARD_KINDS, LookaheadPolicy, lookahead_label
from hearth_env.training.model import HearthQNetwork
from hearth_env.training.policies import HeuristicPolicy, ModelPolicy
from hearth_env.training.rollout import play_episode
from hearth_env.training.tensorize import Tensorizer

ROOT = Path(__file__).parents[2]


class LookaheadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        torch.set_num_threads(1)
        torch.manual_seed(7)
        deck = ["CS2_120", "CS2_182", "CS2_124"] * 10
        cls.match = {
            "decks": [deck, deck],
            "classes": ["mage", "mage"],
            "unrestricted": True,
        }
        cls.env = HearthEnv(ROOT / "data", cls.match, max_steps=400, history_limit=8)
        catalog = CardCatalog.build(cls.env.card_catalog, cls.env.pack_hash, hash_dim=32)
        config = ModelConfig(
            hidden_dim=32,
            text_dim=16,
            card_hash_dim=32,
            transformer_layers=1,
            max_history=8,
            dropout=0,
            allow_concede=False,
        )
        cls.model = HearthQNetwork(catalog, config)
        cls.tensorizer = Tensorizer(catalog, config)

    def play(self, env, steps):
        decision = env.decision
        for _ in range(steps):
            decision = env.step(env.heuristic_action(decision["id"]))["next"]
        return decision

    def test_a_fork_is_independent_and_determined_by_its_seed(self):
        self.env.reset(seed=3)
        before = self.play(self.env, 9)
        twins = [self.env.fork(5), self.env.fork(5)]
        other = self.env.fork(6)
        self.assertEqual(twins[0].decision, before)
        futures = [self.play(fork, 14) for fork in (*twins, other)]
        self.assertEqual(futures[0], futures[1])
        self.assertNotEqual(futures[0], futures[2])  # another deck order
        self.assertEqual(self.env.decision, before)
        self.env.step(self.env.heuristic_action(before["id"]))

    def test_lookahead_plays_a_game_and_prefers_the_better_scored_line(self):
        def play():
            policy = LookaheadPolicy(
                ModelPolicy(self.model, self.tensorizer, device="cpu"),
                candidates=4,
                seed=11,
            )
            return play_episode(self.env, [policy, HeuristicPolicy()], self.match, 12)

        episode = play()
        self.assertNotIn("error", episode)
        self.assertTrue(episode["terminated"])
        records = [s for s in episode["steps"] if "lookahead" in s]
        self.assertTrue(records)
        for step in episode["steps"]:
            if step["decision"]["actor_seat"] == 1:
                self.assertNotIn("lookahead", step)
        for step in records:
            record = step["lookahead"]
            scores = record["scores"]
            self.assertEqual(step["action_index"], record["choice"])
            self.assertLessEqual(len(scores), 4 + 1)  # ending the turn is always tried
            self.assertEqual(scores[str(record["choice"])], max(scores.values()))
            if record["choice"] != record["greedy"]:
                self.assertGreater(
                    scores[str(record["choice"])], scores[str(record["greedy"])]
                )
        # Thinking ahead happens in forks: the same seeds give the same game.
        self.assertEqual(
            [s["action_index"] for s in episode["steps"]],
            [s["action_index"] for s in play()["steps"]],
        )

    def test_without_the_reply_only_the_models_own_seat_is_evaluated(self):
        policy = LookaheadPolicy(
            ModelPolicy(self.model, self.tensorizer, device="cpu"),
            candidates=4,
            reply=False,
            seed=11,
        )
        seen = []
        forward = policy._forward
        policy._forward = lambda items: (
            seen.extend(int(d["actor_seat"]) for d, _ in items) or forward(items)
        )
        episode = play_episode(self.env, [policy, HeuristicPolicy()], self.match, 12)
        self.assertNotIn("error", episode)
        self.assertEqual(set(seen), {0})
        self.assertTrue(any("lookahead" in s for s in episode["steps"]))
        for step in episode["steps"]:
            record = step.get("lookahead")
            if record and step["decision"]["actions"][record["greedy"]]["kind"] != "end_turn":
                kinds = {step["decision"]["actions"][int(i)]["kind"] for i in record["scores"]}
                self.assertNotIn("end_turn", kinds)

    def test_the_opponent_of_a_line_plays_its_dealt_hand_only_when_asked(self):
        from hearth_env.training import lookahead

        def replies(reply_from_hand):
            kinds = set()
            step = lookahead._Line.step

            def spy(line, action, seat):
                if int(line.decision["actor_seat"]) != seat:
                    kinds.add(line.decision["actions"][action]["kind"])
                return step(line, action, seat)

            policy = LookaheadPolicy(
                ModelPolicy(self.model, self.tensorizer, device="cpu"),
                candidates=3,
                reply_from_hand=reply_from_hand,
                seed=11,
            )
            lookahead._Line.step = spy
            try:
                episode = play_episode(self.env, [policy, HeuristicPolicy()], self.match, 12)
            finally:
                lookahead._Line.step = step
            self.assertNotIn("error", episode)
            return kinds

        self.assertLessEqual(replies(False), BOARD_KINDS)
        self.assertTrue(replies(True) & {"play_card", "play_card_at"})

    def test_candidates_merge_placements_and_keep_ending_the_turn(self):
        policy = LookaheadPolicy(
            ModelPolicy(self.model, self.tensorizer, device="cpu"), candidates=2
        )
        action = lambda index, kind, **more: {"index": index, "kind": kind, **more}
        decision = {
            "actions": [
                action(0, "play_card", sources=[4]),
                action(1, "play_card_at", sources=[4], board_position=0),
                action(2, "play_card_at", sources=[9], board_position=0),
                action(3, "play_card_at", sources=[9], board_position=1),
                action(4, "attack", sources=[2], target=1),
                action(5, "end_turn"),
                action(6, "concede"),
            ]
        }
        logits = torch.tensor([0.0, 3.0, 2.0, 2.5, 1.0, -5.0, 9.0])
        # Best placement of each minion, then the turn end; never a concession.
        self.assertEqual(policy._candidates(decision, logits), [1, 3, 5])
        self.assertIn("attack", BOARD_KINDS)
        self.assertNotIn("play_card", BOARD_KINDS)

    def test_a_lookahead_becomes_a_label_only_when_it_tells_actions_apart(self):
        action = lambda index, kind, **more: {"index": index, "kind": kind, **more}
        decision = {
            "actions": [
                action(0, "play_card", sources=[4]),
                action(1, "play_card_at", sources=[4], board_position=0),
                action(2, "attack", sources=[2], target=1),
                action(3, "end_turn"),
            ]
        }
        record = {"greedy": 3, "choice": 1, "scores": {"1": 0.4, "2": 0.39, "3": -1.0}}
        # Both placements of the minion and the near-equal attack are fine.
        self.assertEqual(lookahead_label(decision, record), (1, (0, 1, 2)))
        level = {"greedy": 3, "choice": 3, "scores": {"1": 0.4, "2": 0.4, "3": 0.4}}
        self.assertIsNone(lookahead_label(decision, level))

    def test_a_label_rate_leaves_the_acting_policy_alone(self):
        def play(label_rate):
            base = ModelPolicy(
                self.model, self.tensorizer, device="cpu", sample=True, seed=5
            )
            policy = (
                base
                if label_rate is None
                else LookaheadPolicy(base, candidates=3, label_rate=label_rate, seed=9)
            )
            return play_episode(self.env, [policy, HeuristicPolicy()], self.match, 14)

        alone, labelled = play(None), play(1.0)
        self.assertNotIn("error", labelled)
        self.assertEqual(
            [s["action_index"] for s in alone["steps"]],
            [s["action_index"] for s in labelled["steps"]],
        )
        self.assertEqual(
            [s.get("behavior") for s in alone["steps"]],
            [s.get("behavior") for s in labelled["steps"]],
        )
        self.assertTrue(any("lookahead" in s for s in labelled["steps"]))

    def test_following_plays_the_engine_choice_and_keeps_it_out_of_the_policy_gradient(self):
        import random

        from hearth_env.training.config import TrainConfig
        from hearth_env.training.ppo import build_ppo_experiences, train_ppo_epochs

        base = ModelPolicy(self.model, self.tensorizer, device="cpu", sample=True, seed=5)
        policy = LookaheadPolicy(base, candidates=3, label_rate=1.0, follow=True, seed=9)
        episode = play_episode(self.env, [policy, HeuristicPolicy()], self.match, 14)
        self.assertNotIn("error", episode)
        followed = [s for s in episode["steps"] if "lookahead" in s]
        self.assertTrue(followed)
        for step in followed:
            self.assertEqual(step["action_index"], step["lookahead"]["choice"])
            self.assertIs(step["behavior"]["sampled"], False)
        own = [s for s in episode["steps"] if "behavior" in s and "lookahead" not in s]
        self.assertTrue(all("sampled" not in s["behavior"] for s in own))

        # The recorded probability is the model's own for the action played,
        # so the experiences pass the stale-behaviour check; the followed
        # steps keep their returns but add nothing to the policy loss.
        config = TrainConfig(device="cpu", amp=False, batch_size=64, ppo_epochs=1)
        experiences = build_ppo_experiences(
            [(episode, {0})], self.model, self.tensorizer, config, device="cpu"
        )
        self.assertEqual(
            sum(not e.sampled for e in experiences), len(followed)
        )
        only_followed = [e for e in experiences if not e.sampled]
        for item in only_followed:
            item.old_log_probability -= 1.0  # as if imitation had moved the policy
        optimizer = torch.optim.AdamW(self.model.parameters(), lr=0.0)
        for kl_check in ("minibatch", "epoch"):
            metrics = train_ppo_epochs(
                self.model, optimizer, self.tensorizer, only_followed, config,
                device="cpu", rng=random.Random(0), kl_check=kl_check,
            )
            self.assertEqual(metrics.policy_loss, 0.0)
            self.assertGreater(metrics.value_loss, 0.0)
            self.assertEqual(metrics.approximate_kl, 0.0)
            self.assertFalse(metrics.early_stopped)

if __name__ == "__main__":
    unittest.main()
