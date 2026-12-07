from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

import torch

from hearth_env import HearthEnv
from hearth_env.training.catalog import CardCatalog
from hearth_env.training.checkpoint import load_checkpoint, save_checkpoint
from hearth_env.training.config import ModelConfig
from hearth_env.training.lua_effects import (
    card_programs,
    keyword_effects,
    vocabulary,
)
from hearth_env.training.semantics import KEYWORDS
from hearth_env.training.model import HearthQNetwork
from hearth_env.training.tensorize import (
    AREAS,
    Tensorizer,
    collate,
    tensor_schema_version,
)

ROOT = Path(__file__).parents[2]


class StructuredSemanticsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # Vanilla minions give positions to place between; Fireball has an effect.
        cls.deck = ["CS2_172"] * 15 + ["CS2_029"] * 15
        cls.env = HearthEnv(
            ROOT / "data",
            {
                "decks": [cls.deck, cls.deck],
                "classes": ["mage", "mage"],
                "unrestricted": True,
            },
            seed=3,
        )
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
        )
        torch.manual_seed(0)
        cls.model = HearthQNetwork(cls.catalog, cls.config).eval()
        cls.tensorizer = Tensorizer(cls.catalog, cls.model.config)
        cls.programs = card_programs(cls.catalog.entries)

    def placement_decision(self) -> dict:
        """A main-phase decision that offers a slot between two own minions."""
        decision = self.env.reset(seed=11)
        for _ in range(400):
            actions = decision["actions"]
            own = decision["observation"]["self_player"]["board"]
            if len(own) >= 2 and any(
                a["kind"] == "play_card_at" and a["board_position"] == 1
                for a in actions
            ):
                return deepcopy(decision)
            kinds = {
                e["entity"]: e["kind"] for e in decision["observation"]["entities"]
            }
            # On an empty board a minion is an ordinary ``play_card``.
            minions = [
                a
                for a in actions
                if a["kind"] in {"play_card", "play_card_at"}
                and kinds.get(a["sources"][0]) == "minion"
            ]
            passes = [a for a in actions if a["kind"] in {"end_turn", "mulligan"}]
            decision = self.env.step((minions or passes)[0]["index"])["next"]
            if decision is None:
                break
        self.fail("no placement decision reached")

    def test_structured_config_requires_extended_semantic_architecture(self) -> None:
        with self.assertRaises(ValueError):
            ModelConfig(structured_semantics=True)
        self.assertEqual(tensor_schema_version(self.config), 5)
        self.assertEqual(
            tensor_schema_version(ModelConfig(extended_semantics=True)), 4
        )

    def test_effect_program_reads_the_script_not_the_printed_card(self) -> None:
        fireball = self.programs["CS2_029"]
        words = [word for word, _ in fireball]
        self.assertIn("hook:on_play", words)
        self.assertIn("lib:effects.damage", words)
        self.assertIn("target", words)
        amounts = [round(n[0] * 20) for word, n in fireball if word == "<number>"]
        self.assertEqual(amounts, [6])
        # Vanilla minion: no script behaviour, hence no tokens.
        self.assertEqual(self.programs["CS2_172"], [])
        for program in self.programs.values():
            for word, _ in program:
                self.assertNotIn("fireball", word)
                self.assertFalse(word.startswith("key:name"))

    def test_derivative_cards_do_not_inherit_their_parent_effect(self) -> None:
        parent = [word for word, _ in self.programs["FP1_002"]]
        self.assertIn("hook:on_deathrattle", parent)
        self.assertIn("lib:effects.summon_at", parent)
        self.assertIn("has_derivatives", parent)
        self.assertEqual(self.programs["FP1_002t"], [])
        # A derivative declared as a separate local table owns only that table.
        frostmourne = [word for word, _ in self.programs["ICC_314t1"]]
        self.assertIn("hook:triggers", frostmourne)
        self.assertNotIn("hook:on_play", frostmourne)

    def test_vocabulary_keeps_every_engine_primitive_but_no_private_names(self) -> None:
        keyword_programs = [
            [(word, (a, b)) for word, a, b in program]
            for _, program in self.config.keyword_effects
        ]
        programs = [*self.programs.values(), *keyword_programs]
        shared = set(vocabulary(programs))
        everything = set(vocabulary(programs, minimum_programs=1))
        self.assertLess(len(shared), len(everything))
        dropped = everything - shared
        self.assertTrue(dropped)
        self.assertFalse([word for word in dropped if word.startswith(("ctx:", "lib:"))])
        # Used by one card only, yet an engine effect a new card may reuse.
        self.assertIn("ctx:take_extra_turn", shared)
        self.assertEqual(self.model.config.effect_vocabulary[:3], ("<pad>", "<unk>", "<number>"))
        self.assertEqual(set(self.model.config.effect_vocabulary), shared)

    def test_constructed_cards_receive_their_own_arguments(self) -> None:
        def damage(card: str) -> list[int]:
            program = self.programs[card]
            at = [word for word, _ in program].index("lib:effects.damage")
            return [round(n[0] * 20) for word, n in program[at : at + 3] if word == "<number>"]

        self.assertEqual(damage("LOOT_051"), [2])
        self.assertEqual(damage("LOOT_051t1"), [4])
        self.assertEqual(damage("LOOT_051t2"), [6])

    def test_nested_statistics_and_referenced_cards_are_behaviour(self) -> None:
        # Printed stats of the card itself are static features, not tokens ...
        raptor_like = [word for word, _ in self.programs["CS2_122"]]
        self.assertIn("hook:auras", raptor_like)
        # ... but the same field inside an aura is the effect: +1 Attack.
        self.assertIn("key:attack", raptor_like)
        self.assertNotEqual(self.programs["CS2_122"], self.programs["CS2_222"])
        # "Summon two 1/1": the summoned card is described by its printed facts.
        creeper = self.programs["FP1_002"]
        at = [word for word, _ in creeper].index("<card>")
        self.assertEqual(creeper[at + 1][0], "ref:minion")
        self.assertEqual([round(n[0] * 20) for _, n in creeper[at + 2 : at + 5]], [1, 1, 1])

    def test_single_assignment_locals_are_replaced_by_what_they_refer_to(self) -> None:
        def words(card: str) -> list[str]:
            return [word for word, _ in self.programs[card]]

        # ``local weapon = <opponent's weapon>; destroy(ctx, weapon)``
        ooze = words("EX1_066")
        at = ooze.index("lib:effects.destroy")
        self.assertEqual(
            ooze[at + 1 : at + 6],
            ["ctx:player", "ctx:opponent", "ctx:controller", "self", "field:weapon"],
        )
        self.assertFalse([word for word in ooze if word.startswith(("v", "def:v"))])
        # A loop variable is "each <collection>".
        totem = words("NEW1_009")
        at = totem.index("lib:effects.heal")
        self.assertEqual(totem[at + 1 : at + 4], ["each", "ctx:friendly_minions", "self"])
        # A table that is filled and then passed on keeps one identity.
        blast = words("RLK_015")
        self.assertIn("def:v1", blast)
        self.assertEqual(blast[blast.index("lib:effects.damage_batch") + 1], "v1")
        # The module's own table is the card, never a slot.
        self.assertNotEqual(words("GVG_022")[0], "def:v1")

    def test_a_referenced_card_contributes_its_own_encoding(self) -> None:
        referencing = self.catalog.index("ICC_069")
        mirror_image = self.catalog.index("CS2_027")
        model = HearthQNetwork(self.catalog, self.model.config).eval()
        position = int(model.card_effect_reference_table[referencing].nonzero()[0])
        self.assertEqual(
            int(model.card_effect_reference_table[referencing, position]), mirror_image
        )
        rows = torch.tensor([referencing])
        with torch.no_grad():
            before = model._card_values(rows, model._keyword_values())
            # Change only what the referenced card does.
            model.card_effect_token_table[mirror_image].zero_()
            after = model._card_values(rows, model._keyword_values())
            model.card_effect_reference_table[referencing].zero_()
            unlinked = model._card_values(rows, model._keyword_values())
        self.assertFalse(torch.allclose(before, after))
        self.assertFalse(torch.allclose(after, unlinked))
        trained = HearthQNetwork(self.catalog, self.model.config).train()
        values = trained._card_values(rows, trained._keyword_values())
        # The encoder ends in LayerNorm, whose plain sum is constant.
        (values * torch.arange(values.shape[-1])).sum().backward()
        self.assertGreater(float(trained.card_reference.weight.grad.abs().sum()), 0)

    def test_keywords_contribute_their_module_not_only_a_flag(self) -> None:
        programs = dict(self.config.keyword_effects)
        self.assertEqual(list(programs), list(KEYWORDS))
        self.assertIn("ctx:cancel_event", [word for word, *_ in programs["divine_shield"]])
        decision = self.placement_decision()
        plain = self.tensorizer.encode(decision, self.deck)
        granted = dict(plain)
        granted["entity_keywords"] = plain["entity_keywords"].clone()
        granted["entity_keywords"][0, KEYWORDS.index("divine_shield")] = 1
        model = HearthQNetwork(self.catalog, self.model.config).eval()
        with torch.no_grad():
            # Remove the flag pathway: only the keyword's script can differ.
            width = self.config.entity_state_dim
            model.entity_state[0].weight[:, width : width + len(KEYWORDS)] = 0
            # The value head starts at zero, so compare the policy logits.
            a = model.policy_value(collate([plain]))[0]
            b = model.policy_value(collate([granted]))[0]
        self.assertFalse(torch.allclose(a, b))

    def test_printed_card_text_is_not_an_input(self) -> None:
        decision = self.placement_decision()
        batch = collate([self.tensorizer.encode(decision, self.deck)])
        model = HearthQNetwork(self.catalog, self.model.config).eval()
        with torch.no_grad():
            before = model.policy_value(batch)
            model.card_token_table.zero_()
            model.card_number_table.zero_()
            model._card_cache = None
            after = model.policy_value(batch)
        self.assertTrue(torch.equal(before[0], after[0]))
        self.assertTrue(torch.equal(before[1], after[1]))

    def test_areas_health_and_actionability_are_explicit(self) -> None:
        decision = self.placement_decision()
        encoded = self.tensorizer.encode(decision, self.deck)
        entities = decision["observation"]["entities"]
        self.assertTrue(torch.all(encoded["entity_state"][:, 15] == 0))
        self.assertTrue(
            torch.all(encoded["entity_areas"][: len(entities)].sum(1) == 1)
        )
        playable = {
            source
            for action in decision["actions"]
            if action["kind"] in {"play_card", "play_card_at", "use_hero_power"}
            for source in action["sources"]
        }
        attackers = {
            action["sources"][0]
            for action in decision["actions"]
            if action["kind"] == "attack"
        }
        for i, entity in enumerate(entities):
            self.assertEqual(encoded["entity_areas"][i, AREAS[entity["area"]]], 1)
            self.assertAlmostEqual(
                float(encoded["entity_derived"][i, 0]),
                (entity["max_health"] - entity["damage"]) / 20,
                places=6,
            )
            self.assertEqual(
                bool(encoded["entity_derived"][i, 1]), entity["entity"] in attackers
            )
            self.assertEqual(
                bool(encoded["entity_derived"][i, 2]), entity["entity"] in playable
            )
        hand = [i for i, e in enumerate(entities) if e["area"] == "hand"]
        board = [i for i, e in enumerate(entities) if e["area"] == "board"]
        self.assertTrue(set(encoded["entity_slots"][hand].tolist()).isdisjoint(
            encoded["entity_slots"][board].tolist()
        ))

    def test_placement_actions_reference_both_neighbours(self) -> None:
        decision = self.placement_decision()
        encoded = self.tensorizer.encode(decision, self.deck)
        entities = decision["observation"]["entities"]
        board = decision["observation"]["self_player"]["board"]
        seen_between = False
        for i, action in enumerate(decision["actions"]):
            left, right = encoded["action_neighbors"][i].tolist()
            if action["kind"] != "play_card_at":
                self.assertEqual((left, right), (-1, -1))
                continue
            place = action["board_position"]
            expected_left = board[place - 1] if place > 0 else None
            expected_right = board[place] if place < len(board) else None
            self.assertEqual(
                entities[left]["entity"] if left >= 0 else None, expected_left
            )
            self.assertEqual(
                entities[right]["entity"] if right >= 0 else None, expected_right
            )
            seen_between |= left >= 0 and right >= 0
        self.assertTrue(seen_between)
        # Neighbours change the score of otherwise identical placements.
        changed = dict(encoded)
        changed["action_neighbors"] = torch.full_like(encoded["action_neighbors"], -1)
        with torch.no_grad():
            a = self.model(collate([encoded]))
            b = self.model(collate([changed]))
        self.assertFalse(torch.allclose(a, b))

    def test_mulligan_policy_is_an_independent_decision_per_card(self) -> None:
        decision = deepcopy(self.env.reset(seed=3))
        self.assertEqual(decision["observation"]["phase"], "mulligan")
        with torch.no_grad():
            logits, _ = self.model.policy_value(
                collate([self.tensorizer.encode(decision, self.deck)])
            )
        actions = decision["actions"]
        subsets = {
            tuple(a["sources"]): float(logits[0, i])
            for i, a in enumerate(actions)
            if a["kind"] == "mulligan"
        }
        self.assertEqual(subsets[()], 0.0)
        for cards, value in subsets.items():
            self.assertAlmostEqual(
                value, sum(subsets[(card,)] for card in cards), places=4
            )
        mask = torch.tensor([a["kind"] == "mulligan" for a in actions])
        probability = torch.softmax(
            logits[0].masked_fill(~mask, torch.finfo(logits.dtype).min), 0
        )
        for cards, value in subsets.items():
            if len(cards) != 1:
                continue
            marginal = sum(
                float(probability[i])
                for i, a in enumerate(actions)
                if cards[0] in a["sources"]
            )
            self.assertAlmostEqual(
                marginal, float(torch.sigmoid(torch.tensor(value))), places=4
            )

    def test_mixed_batches_train_every_structured_parameter(self) -> None:
        mulligan = deepcopy(self.env.reset(seed=3))
        placement = self.placement_decision()
        batch = collate(
            [
                self.tensorizer.encode(mulligan, self.deck),
                self.tensorizer.encode(placement, self.deck),
            ]
        )
        model = HearthQNetwork(self.catalog, self.model.config).train()
        logits, value = model.policy_value(batch)
        support = batch["action_mask"] & batch["action_policy_mask"]
        loss = torch.log_softmax(
            logits.masked_fill(~support, torch.finfo(logits.dtype).min), 1
        )[:, 0].sum() + value.sum()
        loss.backward()
        missing = [
            name
            for name, parameter in model.named_parameters()
            if parameter.requires_grad and parameter.grad is None
        ]
        # Printed card text is not a v5 input; the text encoder only reads the
        # prompt and labels of opaque choices, which this batch does not have.
        # No script in this two-card deck names another card either.
        unused = ("card_text.", "card_reference.")
        self.assertEqual([name for name in missing if not name.startswith(unused)], [])
        self.assertTrue(missing)
        for name in ("card_effects.words.weight", "entity_slot.weight"):
            self.assertGreater(float(dict(model.named_parameters())[name].grad.abs().sum()), 0)

    def test_checkpoint_round_trip_keeps_schema_and_vocabulary(self) -> None:
        decision = self.placement_decision()
        batch = collate([self.tensorizer.encode(decision, self.deck)])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "structured.pt"
            save_checkpoint(path, self.model, self.catalog)
            loaded, payload = load_checkpoint(path, self.catalog, strict_pack=True)
        self.assertEqual(payload["tensor_schema_version"], 5)
        self.assertEqual(
            loaded.config.effect_vocabulary, self.model.config.effect_vocabulary
        )
        with torch.no_grad():
            self.assertTrue(
                torch.allclose(self.model.eval()(batch), loaded.eval()(batch), atol=1e-6)
            )

    def test_earlier_schema_is_unchanged(self) -> None:
        config = ModelConfig(
            hidden_dim=32,
            text_dim=16,
            card_hash_dim=32,
            transformer_layers=1,
            dropout=0,
            max_history=16,
            extended_semantics=True,
        )
        model = HearthQNetwork(self.catalog, config)
        encoded = Tensorizer(self.catalog, model.config).encode(
            deepcopy(self.env.reset(seed=3)), self.deck
        )
        self.assertNotIn("entity_areas", encoded)
        self.assertNotIn("action_neighbors", encoded)
        self.assertFalse(hasattr(model, "mulligan_scorer"))
        self.assertEqual(model.config.effect_vocabulary, ())


if __name__ == "__main__":
    unittest.main()
