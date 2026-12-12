import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

import torch
from hearth_env import HearthEnv
from hearth_env._native import validate_expert_label_json
from hearth_env.training.adaptive import deck_paths
from hearth_env.training.catalog import CardCatalog
from hearth_env.training.checkpoint import load_checkpoint, save_checkpoint
from hearth_env.training.config import ModelConfig, TrainConfig
from hearth_env.training.decks import Deck
from hearth_env.training.model import HearthQNetwork
from hearth_env.training.policies import HeuristicPolicy, ModelPolicy
from hearth_env.training.ppo import build_ppo_experiences
from hearth_env.training.rollout import play_episode
from hearth_env.training.study import initial_model
from hearth_env.training.teacher import TeacherQueue
from hearth_env.training.tensorize import Tensorizer, collate
from hearth_env.training.trajectory import episode_samples

ROOT = Path(__file__).parents[2]


class AdaptiveTrainingTest(unittest.TestCase):
    def test_study_initialization_preserves_weights_and_checks_action_support(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "expert.pt"
            save_checkpoint(path, self.model, self.catalog, step=123, phase="bc")
            initialized, provenance = initial_model(self.catalog, path)
            self.assertEqual(provenance["path"], str(path.resolve()))
            self.assertEqual(len(provenance["sha256"]), 64)
            for name, value in self.model.state_dict().items():
                self.assertTrue(torch.equal(value, initialized.state_dict()[name]), name)
            payload = torch.load(path, weights_only=False)
            payload["model_config"]["allow_concede"] = True
            torch.save(payload, path)
            with self.assertRaisesRegex(ValueError, "no-concede"):
                initial_model(self.catalog, path)

    def test_study_initialization_takes_weights_from_an_earlier_engine_and_extends_them(self):
        from hearth_env.training.checkpoint import load_checkpoint

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "earlier.pt"
            save_checkpoint(path, self.model, self.catalog, step=1, phase="ppo")
            payload = torch.load(path, weights_only=False)
            payload["engine_build"] = "an-earlier-build"
            torch.save(payload, path)
            with self.assertRaisesRegex(ValueError, "engine build differs"):
                load_checkpoint(path, self.catalog, strict_pack=True)
            extended, provenance = initial_model(self.catalog, path, hidden_cards=True)
            self.assertEqual(provenance["engine_build"], "an-earlier-build")
            self.assertTrue(extended.config.hidden_cards)
            self.assertFalse(self.model.config.hidden_cards)
            for name, value in self.model.state_dict().items():
                self.assertTrue(torch.equal(value, extended.state_dict()[name]), name)
            self.assertFalse(extended.hidden_context.weight.any())

    def test_expert_deck_scope_includes_all_nine_original_classes(self):
        paths = deck_paths(ROOT / "decks" / "frozen_throne", "regular")
        decks = [Deck.from_file(p) for p in paths]
        self.assertEqual(
            {d.card_class for d in decks},
            {
                "druid",
                "hunter",
                "mage",
                "paladin",
                "priest",
                "rogue",
                "shaman",
                "warlock",
                "warrior",
            },
        )
        self.assertTrue(all(d.strategy != "combo" for d in decks))

    @classmethod
    def setUpClass(cls):
        torch.set_num_threads(1)
        cls.deck = ["CS2_120"] * 30
        cls.match = {
            "decks": [cls.deck, cls.deck],
            "classes": ["mage", "mage"],
            "unrestricted": True,
        }
        cls.env = HearthEnv(ROOT / "data", cls.match, seed=1, history_limit=16)
        cls.catalog = CardCatalog.build(
            cls.env.card_catalog, cls.env.pack_hash, hash_dim=32
        )
        cls.model = HearthQNetwork(
            cls.catalog,
            ModelConfig(
                hidden_dim=32,
                text_dim=16,
                card_hash_dim=32,
                transformer_layers=1,
                dropout=0,
                max_history=16,
                extended_semantics=True,
                allow_concede=False,
            ),
        )
        cls.tensorizer = Tensorizer(cls.catalog, cls.model.config)

    def test_native_expert_binding_and_queue_budget(self):
        self.env.reset(seed=1)
        request = self.env.teacher_request()
        index = next(
            a["index"]
            for a in request["position"]["legal_actions"]
            if a["kind"] != "concede"
        )
        answer = {"request_id": request["request_id"], "action_index": index}
        label = json.loads(
            validate_expert_label_json(json.dumps(request), json.dumps(answer))
        )
        self.assertEqual(label["acceptable_actions"], [index])
        changed = deepcopy(request)
        changed["position"]["viewer"] = 999
        with self.assertRaises(RuntimeError):
            validate_expert_label_json(json.dumps(changed), json.dumps(answer))
        answer["action_index"] = len(request["position"]["legal_actions"])
        with self.assertRaises(RuntimeError):
            validate_expert_label_json(json.dumps(request), json.dumps(answer))
        with tempfile.TemporaryDirectory() as temp:
            queue = TeacherQueue(temp, budget=1)
            _key, status = queue.submit(request, {"split": "train"})
            self.assertEqual(status, "submitted")
            self.assertEqual(queue.submit(request, {})[1], "cached")
            self.assertIsNotNone(queue._claim())
            self.assertIsNone(queue._claim())
            self.assertEqual(queue.summary()["calls"], 1)
            queue.close()
            self.assertFalse(queue.summary()["rate_limited"])
            # A crash left one claimed call. It counts against the original
            # budget; a larger resumed budget can retry the durable request.
            resumed = TeacherQueue(temp, budget=1)
            self.assertIsNone(resumed._claim())
            self.assertEqual(resumed.summary()["states"], {"budget_exhausted": 1})
            expanded = TeacherQueue(temp, budget=2)
            self.assertEqual(expanded._claim()["attempts"], 1)
            self.assertEqual(expanded.summary()["calls"], 2)

    def test_only_validated_expert_labels_enter_adaptive_bc(self):
        decision = self.env.reset(seed=1)
        episode = {
            "source": "adaptive_training",
            "match_config": self.match,
            "steps": [
                {"decision": decision, "action_index": 0},
                {
                    "decision": decision,
                    "action_index": 0,
                    "teacher": {"status": "submitted"},
                },
                {
                    "decision": decision,
                    "action_index": 0,
                    "teacher": {
                        "status": "validated",
                        "label": {"action_index": 1, "acceptable_actions": [1, 2]},
                    },
                },
            ],
        }
        samples = list(episode_samples(episode, behavior_clone=True))
        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0].action_index, 1)
        self.assertEqual(samples[0].acceptable_actions, (1, 2))

    def test_opaque_choice_text_and_owned_memory_survive_checkpoint(self):
        decision = deepcopy(self.env.reset(seed=1))
        decision["actions"] = [
            {"index": i, "kind": "choose", "choice_index": i} for i in range(2)
        ]
        decision["observation"]["pending_choice"] = {
            "prompt": "Choose",
            "options": [
                {"label": "Deal 3 damage to all minions", "value": {}},
                {"label": "Give all minions +2/+2", "value": {}},
            ],
        }
        a = self.tensorizer.encode(decision, self.deck)
        self.assertFalse(
            torch.equal(a["action_text_tokens"][0], a["action_text_tokens"][1])
        )
        remembered = deepcopy(decision)
        remembered["observation"]["known_choices"] = [
            {
                "turn": 1,
                "source": {},
                "prompt": "Choose",
                "option": decision["observation"]["pending_choice"]["options"][0],
            }
        ]
        b = self.tensorizer.encode(remembered, self.deck)
        batch = collate([a, b])
        self.model.eval()
        with torch.no_grad():
            logits, _value = self.model.policy_value(batch)
            context = self.model._encode_semantic_state(batch)[1]
        self.assertFalse(torch.equal(context[0], context[1]))
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "model.pt"
            save_checkpoint(path, self.model, self.catalog)
            restored, payload = load_checkpoint(path, self.catalog, strict_pack=True)
            restored.eval()
            self.assertEqual(payload["tensor_schema_version"], 4)
            with torch.no_grad():
                torch.testing.assert_close(restored.policy_value(batch)[0], logits)

    def test_student_vs_bot_is_on_policy_and_queries_do_not_change_actions(self):
        def play(candidates):
            policy = ModelPolicy(
                self.model, self.tensorizer, device="cpu", seed=91, sample=True
            )
            return play_episode(
                self.env,
                [policy, HeuristicPolicy()],
                self.match,
                91,
                teacher_candidates=candidates,
            )

        episode = play(3)
        self.assertIsNone(episode.get("error"))
        plain = play(0)
        self.assertEqual(
            [s["action_index"] for s in episode["steps"]],
            [s["action_index"] for s in plain["steps"]],
        )
        self.assertEqual(sum("teacher_request" in s for s in episode["steps"]), 3)
        controlled = [s for s in episode["steps"] if s["decision"]["actor_seat"] == 0]
        self.assertTrue(
            all(
                s["decision"]["actions"][s["action_index"]]["kind"] != "concede"
                for s in controlled
            )
        )
        experiences = build_ppo_experiences(
            [(episode, {0})],
            self.model,
            self.tensorizer,
            TrainConfig(batch_size=8),
            device="cpu",
        )
        self.assertEqual(len(experiences), len(controlled))
        controlled[0]["behavior"]["log_probability"] += 1
        with self.assertRaisesRegex(ValueError, "stale/off-policy"):
            build_ppo_experiences(
                [(episode, {0})],
                self.model,
                self.tensorizer,
                TrainConfig(batch_size=8),
                device="cpu",
            )

    def test_real_choice_memory_is_private_and_reset_clears_it(self):
        config = {
            "decks": [["ICC_047"] * 30] * 2,
            "classes": ["druid"] * 2,
            "unrestricted": True,
        }
        env = HearthEnv(ROOT / "data", config, seed=1, history_limit=1)
        owner = None
        for _ in range(100):
            decision = env.decision
            self.assertIsNotNone(decision)
            if owner is not None and decision["actor_seat"] != owner:
                self.assertEqual(decision["observation"]["known_choices"], [])
                break
            actions = decision["actions"]
            choice = next((a for a in actions if a["kind"] == "choose"), None)
            if choice:
                owner = decision["actor_seat"]
                action = choice["index"]
            else:
                action = next(
                    (a["index"] for a in actions if a["kind"] == "play_card"),
                    next((a["index"] for a in actions if a["kind"] == "end_turn"), 0),
                )
            env.step(action)
        self.assertIsNotNone(owner)
        self.assertEqual(len(env._known_choices[owner]), 1)
        env.reset(seed=1)
        self.assertEqual(env._known_choices, [[], []])


if __name__ == "__main__":
    unittest.main()
