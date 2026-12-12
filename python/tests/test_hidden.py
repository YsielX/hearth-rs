from dataclasses import replace
from pathlib import Path
import json
import random
import unittest

import torch

from hearth_env import HearthEnv
from hearth_env.training.catalog import CardCatalog
from hearth_env.training.config import ModelConfig, TrainConfig
from hearth_env.training.hidden import (
    OTHER,
    candidates,
    face_loss,
    face_targets,
    proportional_loss,
    remaining,
    sample_faces,
    with_hidden_cards,
)
from hearth_env.training.lookahead import LookaheadPolicy
from hearth_env.training.model import HearthQNetwork
from hearth_env.training.policies import HeuristicPolicy, ModelPolicy
from hearth_env.training.rollout import play_episode
from hearth_env.training.tensorize import Tensorizer, collate

ROOT = Path(__file__).parents[2]


class HiddenCardsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        torch.set_num_threads(1)
        torch.manual_seed(7)
        deck = ["CS2_120", "CS2_182", "CS2_124", "CS2_119", "CS2_125", "CS2_168"] * 5
        cls.match = {
            "decks": [deck, deck],
            "classes": ["mage", "mage"],
            "unrestricted": True,
        }
        cls.env = HearthEnv(ROOT / "data", cls.match, max_steps=400, history_limit=8)
        cls.catalog = CardCatalog.build(
            cls.env.card_catalog, cls.env.pack_hash, hash_dim=32
        )
        config = ModelConfig(
            hidden_dim=32,
            text_dim=16,
            card_hash_dim=32,
            transformer_layers=1,
            max_history=8,
            dropout=0,
            allow_concede=False,
        )
        cls.plain = HearthQNetwork(cls.catalog, config)
        cls.model = with_hidden_cards(cls.plain, cls.catalog)
        cls.plain_tensorizer = Tensorizer(cls.catalog, config)
        cls.tensorizer = Tensorizer(cls.catalog, cls.model.config)

    def play(self, env, steps):
        decision = env.decision
        for _ in range(steps):
            decision = env.step(env.heuristic_action(decision["id"]))["next"]
        return decision

    def test_the_opponents_hand_is_listed_without_its_faces(self):
        self.env.reset(seed=3)
        decision = self.play(self.env, 9)
        hidden = decision["observation"]["hidden"]
        opponent = decision["observation"]["opponent"]
        hand = [card for card in hidden if card["area"] == "hand"]
        self.assertEqual(len(hand), opponent["hand_size"])
        self.assertEqual([card["position"] for card in hand], list(range(len(hand))))
        self.assertTrue(all("card_id" not in card for card in hand))
        self.assertNotIn("CS2_", json.dumps(hidden))
        # Training can ask for the faces; they are cards of the opponent's list.
        faces = self.env.hidden_faces()
        self.assertEqual(len(faces), len(hidden))
        self.assertTrue(set(faces) <= set(self.match["decks"][0]) | {"GAME_005"})
        self.assertEqual(decision["opponent_deck"], self.match["decks"][0])
        self.assertNotIn("opponent_deck", decision["observation"])

    def test_a_model_given_face_down_cards_starts_out_playing_as_before(self):
        self.env.reset(seed=4)
        decision = self.env.decision
        for _ in range(30):
            deck = self.match["decks"][decision["actor_seat"]]
            with torch.no_grad():
                before = self.plain.eval().policy_value(
                    collate([self.plain_tensorizer.encode(decision, deck)])
                )
                logits, value, prediction = self.model.eval().evaluate(
                    collate([self.tensorizer.encode(decision, deck)]), faces=True
                )
            torch.testing.assert_close(logits, before[0], atol=1e-5, rtol=0)
            torch.testing.assert_close(value, before[1], atol=1e-5, rtol=0)
            places = len(decision["observation"]["hidden"])
            cards = len(candidates(decision))
            self.assertEqual(
                tuple(prediction["faces"].shape), (1, max(places, 1), 1 + cards)
            )
            decision = self.env.step(self.env.heuristic_action(decision["id"]))["next"]
        with self.assertRaisesRegex(ValueError, "does not guess"):
            self.plain.evaluate(
                collate([self.plain_tensorizer.encode(decision, deck)]), faces=True
            )

    def test_targets_ask_only_for_unread_places_outside_the_decks(self):
        self.env.reset(seed=3)
        decision = self.play(self.env, 9)
        faces = self.env.hidden_faces()
        names = candidates(decision)
        targets = face_targets(self.model.config, decision, faces)
        hidden = decision["observation"]["hidden"]
        for i, face in enumerate(faces):
            self.assertEqual(targets[i], names.index(face) + 1 if face in names else OTHER)
        self.assertTrue(targets[len(hidden) :].eq(-1).all())
        # A face the player knows, and a known card in a deck, are not asked.
        known = json.loads(json.dumps(decision))
        known["observation"]["hidden"][0]["card_id"] = faces[0]
        known["observation"]["hidden"][1]["area"] = "deck"
        targets = face_targets(self.model.config, known, faces)
        self.assertEqual(targets[:2].tolist(), [-1, -1])
        self.assertGreaterEqual(int(targets[2]), 0)
        with self.assertRaisesRegex(ValueError, "one true face"):
            face_targets(self.model.config, decision, faces[:-1])

    def test_guesses_never_use_more_copies_than_the_opponent_has_left(self):
        self.env.reset(seed=3)
        decision = self.play(self.env, 21)
        names = candidates(decision)
        left = remaining(decision)
        played = decision["observation"]["opponent"]["history"]["cards_played"]
        listed = [card for card in played if card in names]  # not the Coin
        self.assertTrue(listed)
        self.assertEqual(sum(left.values()), 30 - len(listed))
        hidden = decision["observation"]["hidden"]
        # A head that insists on one card can still only deal its copies.
        logits = torch.zeros(len(hidden), 1 + len(names))
        favourite = max(left, key=left.get)
        logits[:, 0] = -30.0
        logits[:, 1 + names.index(favourite)] = 30.0
        for seed in range(5):
            guesses = sample_faces(decision, logits, random.Random(seed))
            self.assertEqual({entity for entity, _ in guesses} <= {c["entity"] for c in hidden}, True)
            dealt = [card for _, card in guesses]
            self.assertEqual(dealt.count(favourite), min(left[favourite], len(hidden)))
            for card in set(dealt):
                self.assertLessEqual(dealt.count(card), left[card])
        # "Some other card" leaves the place to the fork.
        logits[:, 0] = 60.0
        self.assertEqual(sample_faces(decision, logits, random.Random(0)), [])
        # Dealing from what is left is the yardstick the head is measured by.
        baseline = proportional_loss(decision, self.env.hidden_faces())
        self.assertEqual(len(baseline), len(hidden))
        self.assertTrue(all(value > 0 for value in baseline))

    def test_a_fork_holds_the_guessed_hand(self):
        self.env.reset(seed=3)
        decision = self.play(self.env, 9)
        hidden = decision["observation"]["hidden"]
        guesses = [(hidden[0]["entity"], "CS2_168"), (hidden[1]["entity"], "CS2_119")]
        for seed in range(4):
            fork = self.env.fork(seed, guesses)
            self.assertEqual(fork.decision, decision)
            self.assertEqual(fork.hidden_faces()[:2], ["CS2_168", "CS2_119"])
            self.play(fork, 12)
        self.assertEqual(self.env.decision, decision)

    def test_the_guess_is_trained_alongside_the_policy_and_used_by_the_lookahead(self):
        from hearth_env.training.ppo import build_ppo_experiences, train_ppo_epochs

        model = HearthQNetwork(self.catalog, self.model.config)
        model.load_state_dict(self.model.state_dict())
        policy = ModelPolicy(model, self.tensorizer, device="cpu", sample=True, seed=5)
        episodes = [
            play_episode(self.env, [policy, HeuristicPolicy()], self.match, seed)
            for seed in (14, 15)
        ]
        for episode in episodes:
            self.assertNotIn("error", episode)
            for step in episode["steps"]:
                hidden = step["decision"]["observation"]["hidden"]
                self.assertEqual(len(step.get("hidden_faces", [])), len(hidden))
        config = TrainConfig(
            device="cpu", amp=False, batch_size=16, ppo_epochs=1,
            ppo_learning_rate=3e-3, hidden_coefficient=1.0,
        )
        optimizer = torch.optim.AdamW(model.parameters(), lr=config.ppo_learning_rate)
        losses = []
        for _ in range(6):
            experiences = build_ppo_experiences(
                [(episode, {0}) for episode in episodes], model, self.tensorizer,
                replace(config, ppo_learning_rate=0.0), device="cpu",
            ) if not losses else experiences
            self.assertTrue(all(item.faces is not None for item in experiences))
            metrics = train_ppo_epochs(
                model, optimizer, self.tensorizer, experiences, config,
                device="cpu", rng=random.Random(0), target_kl=1e9,
            )
            self.assertGreater(metrics.hidden_places, 0)
            self.assertTrue(0.0 <= metrics.hidden_accuracy <= 1.0)
            losses.append(metrics.hidden_loss)
        self.assertLess(losses[-1], losses[0])
        with self.assertRaisesRegex(ValueError, "hidden_cards"):
            build_ppo_experiences(
                [(episodes[0], {0})], self.plain, self.plain_tensorizer, config, device="cpu"
            )

        # A lookahead that guesses hands the same guess to every candidate.
        guessing = LookaheadPolicy(
            ModelPolicy(model, self.tensorizer, device="cpu"),
            candidates=3, samples=2, reply_from_hand=True, guess=True, seed=11,
        )
        seen = []
        real_fork = self.env.fork
        self.env.fork = lambda seed, guesses=(): seen.append((seed, tuple(guesses))) or real_fork(seed, guesses)
        try:
            episode = play_episode(self.env, [guessing, HeuristicPolicy()], self.match, 12)
        finally:
            del self.env.fork
        self.assertNotIn("error", episode)
        self.assertTrue(any(guesses for _, guesses in seen))
        by_seed = {}
        for seed, guesses in seen:
            self.assertEqual(by_seed.setdefault(seed, guesses), guesses)
        with self.assertRaisesRegex(ValueError, "guess needs"):
            LookaheadPolicy(
                ModelPolicy(self.plain, self.plain_tensorizer, device="cpu"), guess=True
            )


if __name__ == "__main__":
    unittest.main()
