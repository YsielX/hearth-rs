from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import random
import tempfile
import unittest

import torch

from hearth_env import HearthEnv
from hearth_env.training.adaptive import deck_paths
from hearth_env.training.catalog import CardCatalog
from hearth_env.training.checkpoint import load_checkpoint, save_checkpoint
from hearth_env.training.config import ModelConfig, TrainConfig
from hearth_env.training.decks import Deck, DeckPool
from hearth_env.training.lua_effects import card_source, keyword_effects
from hearth_env.training.model import HearthQNetwork
from hearth_env.training.policies import HeuristicPolicy, ModelPolicy
from hearth_env.training.ppo import build_ppo_experiences, train_ppo_epochs
from hearth_env.training.pretrained_vectors import apply_vectors
from hearth_env.training.rollout import play_episode
from hearth_env.training.semantics import KEYWORDS
from hearth_env.training.study import HOLDOUT, apply_card_split, scheduled_matches
from hearth_env.training.tensorize import AREAS, Tensorizer, collate
from hearth_env.training.transition import (
    AREA_CLASSES,
    ENTITY_SCALE,
    GONE,
    NEW_SCALE,
    PLAYER_FIELDS,
    PLAYER_SCALE,
    SKIPPED_KINDS,
    collate_targets,
    transition_errors,
    transition_loss,
    transition_pairs,
    transition_targets,
)
from hearth_env.training.transition_data import RandomDecks, held_out_cards

ROOT = Path(__file__).parents[2]


class TransitionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # Vanilla minions to fight with; Fireball damages; Arcane Intellect draws.
        cls.deck = ["CS2_172"] * 10 + ["CS2_029"] * 10 + ["CS2_023"] * 10
        cls.match = {
            "decks": [cls.deck, cls.deck],
            "classes": ["mage", "mage"],
            "unrestricted": True,
        }
        cls.env = HearthEnv(ROOT / "data", cls.match, seed=3)
        cls.catalog = CardCatalog.build(
            cls.env.card_catalog, cls.env.pack_hash, hash_dim=32
        )
        cls.config = ModelConfig(
            hidden_dim=32,
            text_dim=16,
            card_hash_dim=32,
            transformer_layers=1,
            dropout=0,
            max_history=16,
            allow_concede=False,
            extended_semantics=True,
            structured_semantics=True,
            keyword_effects=keyword_effects(ROOT / "data", KEYWORDS),
            transition_head=True,
        )
        torch.manual_seed(0)
        cls.model = HearthQNetwork(cls.catalog, cls.config).eval()
        cls.tensorizer = Tensorizer(cls.catalog, cls.model.config)
        cls.episode = play_episode(
            cls.env, [HeuristicPolicy(0.3, 1), HeuristicPolicy(0.3, 2)], cls.match, 5
        )
        cls.pairs = list(transition_pairs(cls.episode))

    def batch(self, pairs):
        inputs = collate([self.tensorizer.encode(d, deck) for d, _, _, deck in pairs])
        targets = collate_targets(
            [
                transition_targets(self.config.max_entities, d, following)
                for d, _, following, _ in pairs
            ],
            inputs["entity_mask"].shape[1],
        )
        return inputs, targets, torch.tensor([index for _, index, _, _ in pairs])

    def find(self, kind: str, card: str | None = None):
        for pair in self.pairs:
            decision, index = pair[0], pair[1]
            action = decision["actions"][index]
            if action["kind"] != kind:
                continue
            entities = {e["entity"]: e for e in decision["observation"]["entities"]}
            if card is None or entities[action["sources"][0]]["card_id"] == card:
                return pair
        self.fail(f"episode has no {kind} of {card}")

    def test_pairs_are_one_players_consecutive_states(self) -> None:
        self.assertGreater(len(self.pairs), 20)
        for decision, index, following, deck in self.pairs:
            self.assertNotIn(decision["actions"][index]["kind"], SKIPPED_KINDS)
            self.assertEqual(decision["actor_seat"], following["actor_seat"])
            self.assertEqual(deck, self.deck)

    def test_a_spell_leaves_the_hand_and_its_damage_is_a_target(self) -> None:
        decision, index, following, _ = pair = self.find("play_card", "CS2_029")
        action = decision["actions"][index]
        entities = decision["observation"]["entities"]
        position = {e["entity"]: i for i, e in enumerate(entities)}
        targets = transition_targets(self.config.max_entities, decision, following)
        self.assertEqual(int(targets["next_area"][position[action["sources"][0]]]), GONE)
        victim = position[action["target"]]
        if targets["next_present"][victim]:
            damage = targets["next_delta"][victim, 2] * ENTITY_SCALE[2]
            armor = targets["next_delta"][victim, 3] * ENTITY_SCALE[3]
            self.assertAlmostEqual(float(damage - armor), 6.0)
        else:
            self.assertEqual(int(targets["next_area"][victim]), GONE)
        mana = PLAYER_FIELDS.index("mana")
        self.assertAlmostEqual(float(targets["next_player"][mana]) * PLAYER_SCALE, -4.0)
        # Padding rows are ignored by the loss.
        self.assertTrue(targets["next_area"][len(entities) :].eq(-100).all())
        del pair

    def test_drawn_cards_are_new_hand_entities(self) -> None:
        decision, _, following, _ = self.find("play_card", "CS2_023")
        targets = transition_targets(self.config.max_entities, decision, following)
        hand = PLAYER_FIELDS.index("hand_size")
        deck = PLAYER_FIELDS.index("deck_size")
        drawn = -float(targets["next_player"][deck]) * PLAYER_SCALE
        self.assertGreaterEqual(drawn, 1)
        # One card left the hand and the drawn ones arrived, up to the hand limit.
        self.assertLessEqual(float(targets["next_player"][hand]) * PLAYER_SCALE, drawn - 1)
        new_hand = float(targets["next_new"][AREAS["hand"]]) * NEW_SCALE[AREAS["hand"]]
        self.assertEqual(new_hand, float(targets["next_player"][hand]) * PLAYER_SCALE + 1)

    def test_a_new_head_predicts_that_nothing_changes(self) -> None:
        inputs, targets, actions = self.batch(self.pairs[:16])
        with torch.no_grad():
            _, _, prediction = self.model.evaluate(inputs, actions)
        self.assertEqual(prediction["area"].shape[-1], AREA_CLASSES)
        sources = inputs["action_sources"][torch.arange(len(actions)), actions]
        predicted = transition_errors(prediction, targets, inputs["entity_mask"], sources)
        unchanged = transition_errors(None, targets, inputs["entity_mask"], sources)
        torch.testing.assert_close(predicted, unchanged)
        self.assertGreater(float(unchanged.sum()), 0)
        # Effects are a part of the whole change, never more than all of it.
        self.assertTrue((unchanged[:, -1] <= unchanged[:, :-1].sum(1)).all())
        self.assertTrue((unchanged[:, -1] < unchanged[:, :-1].sum(1)).any())

    def test_exact_predictions_have_no_error(self) -> None:
        inputs, targets, actions = self.batch(self.pairs[:16])
        sources = inputs["action_sources"][torch.arange(len(actions)), actions]
        area = torch.nn.functional.one_hot(
            targets["next_area"].clamp_min(0), AREA_CLASSES
        ).float()
        exact = {
            "area": area * 100,
            "delta": targets["next_delta"],
            "flags": (targets["next_flags"] * 2 - 1) * 100,
            "player": targets["next_player"],
            "new": targets["next_new"],
        }
        errors = transition_errors(exact, targets, inputs["entity_mask"], sources)
        self.assertEqual(float(errors.sum()), 0.0)
        loss, parts = transition_loss(exact, targets, inputs["entity_mask"])
        self.assertLess(float(loss), 1e-4)
        self.assertEqual(set(parts), {"area", "delta", "flags", "player", "new"})

    def test_prediction_trains_the_card_encoder_and_leaves_the_policy_alone(self) -> None:
        model = HearthQNetwork(self.catalog, self.config).train()
        inputs, targets, actions = self.batch(self.pairs[:16])
        _, _, prediction = model.evaluate(inputs, actions)
        # Move the outputs off their zero start so the encoder receives a gradient.
        for output in (model.transition_head.entity_output[-1], model.transition_head.state_output[-1]):
            torch.nn.init.normal_(output.weight, std=0.1)
        _, _, prediction = model.evaluate(inputs, actions)
        loss, _ = transition_loss(prediction, targets, inputs["entity_mask"])
        loss.backward()
        self.assertGreater(float(model.card_effects.words.weight.grad.abs().sum()), 0)
        self.assertGreater(float(model.entity_encoder.layers[0].linear1.weight.grad.abs().sum()), 0)
        self.assertIsNone(model.action_scorer[-1].weight.grad)
        self.assertIsNone(model.value_head[-1].weight.grad)

        torch.manual_seed(7)
        plain = HearthQNetwork(self.catalog, replace(self.config, transition_head=False)).eval()
        torch.manual_seed(7)
        headed = HearthQNetwork(self.catalog, self.config).eval()
        with torch.no_grad():
            torch.testing.assert_close(plain(inputs), headed(inputs))
            with self.assertRaisesRegex(ValueError, "no transition head"):
                plain.evaluate(inputs, actions)

    def test_checkpoint_keeps_the_head_and_pretrained_vectors(self) -> None:
        config = replace(self.config, effect_word_dim=8, card_vector_dim=8)
        model = HearthQNetwork(self.catalog, config).eval()
        words = [w for w in model.config.effect_vocabulary if w.startswith("ctx:")]
        cards = sorted(self.catalog.entries)[:50]
        with tempfile.TemporaryDirectory() as directory:
            vectors = Path(directory) / "vectors.pt"
            torch.save(
                {
                    "pack_hash": self.catalog.pack_hash,
                    "words": words,
                    "word_vectors": torch.randn(len(words), 8).half(),
                    "cards": cards,
                    "card_vectors": torch.randn(len(cards), 8).half(),
                },
                vectors,
            )
            matched = apply_vectors(model, self.catalog, vectors)
            self.assertEqual(matched, {"words": len(words), "cards": len(cards)})
            path = Path(directory) / "model.pt"
            save_checkpoint(path, model, self.catalog)
            loaded, _ = load_checkpoint(path, self.catalog, strict_pack=True)
        self.assertTrue(loaded.config.transition_head)
        torch.testing.assert_close(loaded.effect_word_vectors, model.effect_word_vectors)
        torch.testing.assert_close(loaded.card_vectors, model.card_vectors)
        inputs, _, actions = self.batch(self.pairs[:4])
        with torch.no_grad():
            a = model.evaluate(inputs, actions)
            b = loaded.eval().evaluate(inputs, actions)
        torch.testing.assert_close(a[0], b[0])
        torch.testing.assert_close(a[2]["delta"], b[2]["delta"])

    def test_pretrained_word_vectors_reach_words_training_never_shows(self) -> None:
        config = replace(self.config, effect_word_dim=8, effect_word_learned=False)
        model = HearthQNetwork(self.catalog, config).eval()
        # No parameter belongs to one word: the learned table is zero and frozen.
        self.assertFalse(model.card_effects.words.weight.requires_grad)
        self.assertEqual(float(model.card_effects.words.weight.abs().sum()), 0.0)
        word = model.config.effect_vocabulary.index("ctx:summon")
        tokens = torch.tensor([[word]])
        numbers = torch.zeros(1, 1, 2)
        with torch.no_grad():
            before = model._effect_values(tokens, numbers)
            model.effect_word_vectors[word] = torch.randn(8)
            after = model._effect_values(tokens, numbers)
        self.assertFalse(torch.allclose(before, after))
        with self.assertRaisesRegex(ValueError, "structured semantics"):
            replace(config, structured_semantics=False)

    def test_printed_text_is_an_optional_second_reading_of_a_card(self) -> None:
        torch.manual_seed(1)
        scripts = HearthQNetwork(self.catalog, self.config).eval()
        both = HearthQNetwork(self.catalog, replace(self.config, printed_text=True)).eval()
        both.load_state_dict(scripts.state_dict())
        fireball = self.catalog.card_ids.index("CS2_029")
        vanilla = self.catalog.card_ids.index("CS2_172")
        with torch.no_grad():
            a, b = scripts._semantic_card_table(), both._semantic_card_table()
            # Same weights: the cards differ exactly by their encoded text.
            text = both.card_text(both.card_token_table, both.card_number_table)
        torch.testing.assert_close(b[fireball], a[fireball] + text[fireball])
        self.assertFalse(torch.allclose(a[fireball], b[fireball]))
        self.assertEqual(int(both.card_token_table[vanilla].ne(0).sum()), 0)
        # Training: the prediction loss reaches the text encoder only with the option.
        inputs, targets, actions = self.batch(self.pairs[:8])
        for model, expected in ((scripts, False), (both, True)):
            # A new head ignores its inputs; give it something to pass back.
            for layer in model.transition_head.modules():
                if isinstance(layer, torch.nn.Linear) and not layer.weight.any():
                    torch.nn.init.normal_(layer.weight, std=0.02)
            _, _, prediction = model.train().evaluate(inputs, actions)
            transition_loss(prediction, targets, inputs["entity_mask"])[0].backward()
            gradient = model.card_text.words.weight.grad
            self.assertEqual(
                gradient is not None and bool(gradient.abs().sum() > 0), expected
            )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model.pt"
            save_checkpoint(path, both, self.catalog)
            loaded, _ = load_checkpoint(path, self.catalog, strict_pack=True)
        self.assertTrue(loaded.config.printed_text)
        with self.assertRaisesRegex(ValueError, "printed_text"):
            ModelConfig(extended_semantics=True, printed_text=True)

    def test_ppo_trains_the_prediction_on_its_own_decisions(self) -> None:
        torch.manual_seed(3)
        model = HearthQNetwork(self.catalog, self.config).eval()
        tensorizer = Tensorizer(self.catalog, model.config)
        student = ModelPolicy(model, tensorizer, device="cpu", sample=True, seed=1)
        episode = play_episode(self.env, [student, HeuristicPolicy()], self.match, 12)
        config = TrainConfig(batch_size=16, ppo_epochs=1, transition_coefficient=0.1)
        experiences = build_ppo_experiences(
            [(episode, {0})], model, tensorizer, config, device="cpu"
        )
        own = [s for s in episode["steps"] if s["decision"]["actor_seat"] == 0]
        self.assertEqual(len(experiences), len(own))
        with_target = [e for e in experiences if e.transition is not None]
        self.assertTrue(0 < len(with_target) < len(experiences))
        for item in experiences:
            kind = item.decision["actions"][item.action_index]["kind"]
            if kind in SKIPPED_KINDS:
                self.assertIsNone(item.transition)
        before = model.transition_head.entity_output[-1].weight.clone()
        metrics = train_ppo_epochs(
            model, torch.optim.SGD(model.parameters(), lr=0.01), tensorizer,
            experiences, config, device="cpu", rng=random.Random(1), target_kl=1e9,
        )
        self.assertEqual(metrics.transition_samples, len(with_target))
        self.assertGreater(metrics.transition_loss, 0)
        self.assertFalse(torch.equal(before, model.transition_head.entity_output[-1].weight))

        off = train_ppo_epochs(
            model, torch.optim.SGD(model.parameters(), lr=0), tensorizer, experiences,
            replace(config, transition_coefficient=0.0), device="cpu",
            rng=random.Random(1), target_kl=1e9,
        )
        self.assertEqual((off.transition_samples, off.transition_loss), (0, 0.0))
        plain = HearthQNetwork(
            self.catalog, replace(self.config, transition_head=False)
        ).eval()
        with self.assertRaisesRegex(ValueError, "transition head"):
            build_ppo_experiences([(episode, {0})], plain, tensorizer, config, device="cpu")

    def test_card_source_is_behaviour_without_presentation(self) -> None:
        known = frozenset(self.catalog.entries)
        source = card_source(self.catalog.entries["EX1_066"]["lua_source"], "EX1_066", known)
        self.assertIn("cardlib.effects.destroy", source)
        self.assertIn("on_battlecry", source)
        for hidden in ("Acidic", "Battlecry:", "EX1_066", "LEGACY"):
            self.assertNotIn(hidden, source)

    def test_random_bot_actions_are_reproducible_and_never_concede(self) -> None:
        def kinds(seed: int) -> list[str]:
            episode = play_episode(
                self.env, [HeuristicPolicy(1.0, seed), HeuristicPolicy(1.0, seed + 1)],
                self.match, 9,
            )
            return [s["decision"]["actions"][s["action_index"]]["kind"] for s in episode["steps"]]

        first = kinds(4)
        self.assertEqual(first, kinds(4))
        self.assertNotIn("concede", first)
        with self.assertRaises(ValueError):
            HeuristicPolicy(1.5)

    def test_held_out_cards_stay_out_of_training_decks(self) -> None:
        anchor = Deck("anchor", "mage", tuple(self.deck), "HERO_08bp", unrestricted=True)
        pool = DeckPool(
            self.catalog, [anchor], curated_probability=0.0, perturb_probability=0.0,
            card_pool="all",
        )
        deckable = sorted({card for cards in pool._pools.values() for card in cards})
        held = frozenset(held_out_cards(deckable, 0.1, 0))
        self.assertEqual(held, frozenset(held_out_cards(deckable, 0.1, 0)))
        self.assertTrue(0.05 < len(held) / len(deckable) < 0.15)
        decks = RandomDecks(pool, frozenset(deckable) - held, held)
        rng = random.Random(0)
        for _ in range(40):
            deck = decks.sample(rng)
            self.assertEqual(len(deck.cards), 30)
            self.assertFalse(held.intersection(deck.cards))
            self.assertEqual(sum(card in held for card in decks.sample(rng, 10).cards), 10)

    def test_card_split_replaces_held_out_cards_and_pairs_the_evaluation(self) -> None:
        paths = [
            path
            for path in deck_paths(ROOT / "decks/frozen_throne", "regular")
            if not set(Deck.from_file(path).cards).intersection(HOLDOUT)
        ][:60]
        originals = [Deck.from_file(path) for path in paths]
        used = sorted({card for deck in originals for card in deck.cards})
        held = frozenset(held_out_cards(used, 0.15, 1))
        decks = {"train": originals[:48], "validation": originals[48:]}
        cleaned, with_held, replaced = apply_card_split(decks, held, self.catalog)
        for split, members in cleaned.items():
            for before, after in zip(decks[split], members, strict=True):
                self.assertFalse(held.intersection(after.cards))
                self.assertEqual(len(before.cards), len(after.cards))
                self.assertEqual(before.card_class, after.card_class)
                # Cards that were not held out stay where they are.
                for old, new in zip(before.cards, after.cards, strict=True):
                    self.assertTrue(old == new or old in held)
        self.assertTrue(with_held)
        for deck, clean in zip(with_held, replaced, strict=True):
            self.assertGreaterEqual(sum(card in held for card in deck.cards), 3)
            self.assertFalse(held.intersection(clean.cards))
            self.assertEqual(deck.name, clean.name)
        again = apply_card_split(decks, held, self.catalog)[2]
        self.assertEqual([d.cards for d in replaced], [d.cards for d in again])
        a = scheduled_matches(with_held, 6, 3)
        b = scheduled_matches(replaced, 6, 3)
        self.assertEqual([m["classes"] for m in a], [m["classes"] for m in b])
        self.assertNotEqual([m["decks"] for m in a], [m["decks"] for m in b])


if __name__ == "__main__":
    unittest.main()
