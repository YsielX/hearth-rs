"""Processes that play the games and compute the gradient of their own share."""

from __future__ import annotations

import random
import tempfile
import unittest
from pathlib import Path

import torch

from hearth_env import HearthEnv
from hearth_env.training.catalog import CardCatalog
from hearth_env.training.checkpoint import load_checkpoint, save_checkpoint
from hearth_env.training.config import ModelConfig, TrainConfig
from hearth_env.training.lua_effects import keyword_effects
from hearth_env.training.model import HearthQNetwork
from hearth_env.training.policies import HeuristicPolicy, ModelPolicy
from hearth_env.training.pooled import (
    Shard,
    TrainingPool,
    bind_parameters,
    combine,
    parameter_count,
    share_parameters,
)
from hearth_env.training.ppo import build_ppo_experiences, ppo_terms
from hearth_env.training.rollout import RolloutJob, play_episode
from hearth_env.training.semantics import KEYWORDS
from hearth_env.training.tensorize import Tensorizer, collate

ROOT = Path(__file__).parents[2]
DECK = ["CS2_120", "CS2_182", "CS2_124", "CS2_119", "CS2_125", "CS2_168"] * 5
MATCH = {"decks": [DECK, DECK], "classes": ["mage", "mage"], "unrestricted": True}
MODEL = ModelConfig(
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
    hidden_cards=True,
)
TRAIN = TrainConfig(
    seed=0,
    device="cpu",
    amp=False,
    batch_size=24,
    ppo_epochs=2,
    ppo_learning_rate=1e-3,
    hidden_coefficient=0.25,
    transition_coefficient=0.05,
)


def flat_gradient(model, loss):
    """The gradient of ``loss`` laid out like the shared parameters."""
    out = torch.zeros(parameter_count(model))
    offset = 0
    for parameter in model.parameters():
        size = parameter.numel()
        if parameter.requires_grad:
            (gradient,) = torch.autograd.grad(
                loss, [parameter], retain_graph=True, allow_unused=True
            )
            if gradient is not None:
                out[offset : offset + size] = gradient.reshape(-1)
        offset += size
    return out


class SharesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        torch.set_num_threads(1)
        torch.manual_seed(11)
        cls.env = HearthEnv(ROOT / "data", MATCH, seed=3, history_limit=32)
        cls.catalog = CardCatalog.build(
            cls.env.card_catalog, cls.env.pack_hash, hash_dim=32
        )
        cls.model = HearthQNetwork(cls.catalog, MODEL)
        cls.tensorizer = Tensorizer(cls.catalog, MODEL)
        episodes = []
        for seed in (21, 22, 23):
            policy = ModelPolicy(
                cls.model, cls.tensorizer, device="cpu", sample=True, seed=seed
            )
            policy.keep_encoding = True
            episode = play_episode(cls.env, [policy, HeuristicPolicy()], MATCH, seed)
            episodes.append((episode, {0}))
        cls.experiences = build_ppo_experiences(
            episodes, cls.model, cls.tensorizer, TRAIN, device="cpu"
        )

    def shards(self, count=3):
        shards = [Shard(self.model, TRAIN, index=index) for index in range(count)]
        scalars = [
            shard.load(self.experiences[index::count])
            for index, shard in enumerate(shards)
        ]
        advantages = torch.tensor([a for s in scalars for a in s["advantage"]])
        mean, deviation = float(advantages.mean()), float(advantages.std(unbiased=False))
        for shard in shards:
            shard.normalise(mean, deviation)
        return shards, mean, deviation

    def test_the_batch_has_what_the_loss_needs(self):
        self.assertGreater(len(self.experiences), 30)
        self.assertTrue(any(item.transition is not None for item in self.experiences))
        self.assertTrue(
            any(item.faces is not None and item.faces.ge(0).any() for item in self.experiences)
        )

    def test_an_epoch_deals_every_experience_once(self):
        shards, _, _ = self.shards()
        for shard in shards:
            plan = shard.plan(7, 4)
            dealt = sorted(index for chunk in shard.chunks for index in chunk)
            self.assertEqual(dealt, list(range(len(shard.experiences))))
            self.assertEqual([count for count, _ in plan], [len(c) for c in shard.chunks])
            sizes = [len(chunk) for chunk in shard.chunks]
            self.assertLessEqual(max(sizes) - min(sizes), 1)

    def test_shares_sum_to_the_gradient_of_the_whole_minibatch(self):
        shards, mean, deviation = self.shards()
        plans = [shard.plan(7, 2) for shard in shards]
        for step in range(2):
            total = sum(plan[step][0] for plan in plans)
            places = sum(plan[step][1] for plan in plans)
            buffers = torch.zeros(len(shards), parameter_count(self.model))
            replies = [
                shard.gradient(step, total, places, buffers[index])
                for index, shard in enumerate(shards)
            ]
            # The same experiences as one minibatch, weighted as train_ppo_epochs does.
            selected = [
                shard.experiences[index] for shard in shards for index in shard.chunks[step]
            ]
            self.assertEqual(len(selected), total)
            self.model.eval()
            terms = ppo_terms(
                self.model,
                selected,
                collate([item.encoding[1] for item in selected]),
                [(item.advantage - mean) / max(deviation, 1e-8) for item in selected],
                TRAIN,
                device="cpu",
            )
            loss = (
                terms.policy
                + TRAIN.value_coefficient * terms.value
                - TRAIN.entropy_coefficient * terms.entropy
                + TRAIN.transition_coefficient * terms.predicted * (terms.rows / total)
                + TRAIN.hidden_coefficient * terms.hidden
            )
            self.assertGreater(terms.rows, 0)
            self.assertEqual(terms.guessed["places"], places)
            self.assertGreater(places, 0)
            whole = flat_gradient(self.model, loss)
            summed = buffers.sum(0)
            self.assertGreater(float(whole.abs().max()), 1e-3)
            self.assertLess(float((summed - whole).abs().max()), 2e-5)
            self.assertAlmostEqual(sum(r["loss"] for r in replies), float(loss), places=4)
            self.assertAlmostEqual(
                sum(r["kl"] for r in replies) / max(sum(r["sampled"] for r in replies), 1),
                float(
                    (
                        (torch.exp(terms.log_probability - terms.old_log) - 1)
                        - (terms.log_probability - terms.old_log)
                    ).mean()
                ),
                places=5,
            )

    def test_checking_a_sample_gives_the_same_experiences(self):
        episodes = []
        for seed in (31, 32):
            policy = ModelPolicy(
                self.model, self.tensorizer, device="cpu", sample=True, seed=seed
            )
            policy.keep_encoding = True
            episode = play_episode(self.env, [policy, HeuristicPolicy()], MATCH, seed)
            episodes.append((episode, {0}))
        build = lambda **options: build_ppo_experiences(
            episodes, self.model, self.tensorizer, TRAIN, device="cpu", **options
        )
        every, some = build(), build(verify=5)
        self.assertGreater(len(every), 5)
        self.assertEqual(
            [(e.old_log_probability, e.old_value, e.advantage) for e in every],
            [(e.old_log_probability, e.old_value, e.advantage) for e in some],
        )
        # A recorded value the model would not give is caught where it is checked.
        steps = [s for s in episodes[0][0]["steps"] if "behavior" in s]
        steps[0]["behavior"]["value"] += 0.5
        with self.assertRaisesRegex(ValueError, "stale"):
            build(verify=5)
        with self.assertRaisesRegex(ValueError, "stale"):
            build()
        steps[0]["behavior"]["value"] -= 0.5
        # One that is not among the checked ones is not.
        steps[1]["behavior"]["value"] += 0.5
        build(verify=1)
        with self.assertRaisesRegex(ValueError, "stale"):
            build()

    def test_an_empty_share_gives_no_gradient(self):
        shard = Shard(self.model, TRAIN)
        shard.load([])
        shard.normalise(0.0, 1.0)
        self.assertEqual(shard.plan(1, 2), [(0, 0), (0, 0)])
        out = torch.ones(parameter_count(self.model))
        self.assertEqual(shard.gradient(0, 10, 0, out), {"count": 0})
        self.assertEqual(float(out.abs().sum()), 0.0)

    def test_a_parameter_no_share_reached_keeps_no_gradient(self):
        model = HearthQNetwork(self.catalog, MODEL)
        trainable = [p for p in model.parameters() if p.requires_grad]
        used = [index != 0 for index in range(len(trainable))]
        combine(model, torch.ones(parameter_count(model)), [{"count": 3, "used": used}])
        self.assertIsNone(trainable[0].grad)
        self.assertTrue(all(p.grad is not None for p in trainable[1:]))
        self.assertTrue(
            all(p.grad is None for p in model.parameters() if not p.requires_grad)
        )

    def test_shared_parameters_are_the_models_own(self):
        model = HearthQNetwork(self.catalog, MODEL)
        before = [p.detach().clone() for p in model.parameters()]
        flat = share_parameters(model)
        self.assertTrue(flat.is_shared())
        for parameter, old in zip(model.parameters(), before, strict=True):
            self.assertTrue(torch.equal(parameter, old))
        other = HearthQNetwork(self.catalog, MODEL)
        bind_parameters(other, flat)
        with torch.no_grad():
            flat.add_(1.0)
        for mine, theirs, old in zip(
            model.parameters(), other.parameters(), before, strict=True
        ):
            self.assertTrue(torch.equal(mine, old + 1.0))
            self.assertTrue(torch.equal(theirs, mine))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "model.pt"
            save_checkpoint(path, model, self.catalog, phase="test")
            loaded, _ = load_checkpoint(path, self.catalog)
        for mine, theirs in zip(model.parameters(), loaded.parameters(), strict=True):
            self.assertTrue(torch.equal(mine, theirs))


class PoolTest(unittest.TestCase):
    def test_processes_play_and_train_the_shared_model(self):
        torch.set_num_threads(1)
        torch.manual_seed(5)
        env = HearthEnv(ROOT / "data", MATCH, seed=3, history_limit=32)
        catalog = CardCatalog.build(env.card_catalog, env.pack_hash, hash_dim=32)
        model = HearthQNetwork(catalog, MODEL)
        optimizer = torch.optim.AdamW(model.parameters(), lr=TRAIN.ppo_learning_rate)
        jobs = [
            RolloutJob(
                MATCH,
                100 + index,
                (
                    {"kind": "model", "sample": True, "train": True},
                    {"kind": "heuristic"},
                ),
            )
            for index in range(6)
        ]
        with tempfile.TemporaryDirectory() as folder:
            architecture = Path(folder) / "actor.pt"
            save_checkpoint(architecture, model, catalog, phase="actor")
            pool = TrainingPool(
                ROOT / "data", MATCH, model, TRAIN, architecture, workers=2,
                history_limit=32, card_hash_dim=32,
            )
            try:
                rng = random.Random(3)
                first = pool.collect(jobs, keep=2, annotations={"split": "train"})
                self.assertEqual(first["games"], 6)
                self.assertEqual(first["failed"], 0)
                self.assertGreater(first["experiences"], 30)
                self.assertEqual([e["seed"] for e in first["kept"]], [100, 101])
                for episode in first["kept"]:
                    self.assertEqual(episode["split"], "train")
                    self.assertEqual(episode["training_seats"], [0])
                    self.assertFalse(any("encoding" in s for s in episode["steps"]))
                before = pool.flat.clone()
                metrics = pool.train(optimizer, rng=rng, target_kl=1e9)
                self.assertEqual(metrics.collected_experiences, first["experiences"])
                self.assertEqual(
                    metrics.updates, 2 * -(-first["experiences"] // TRAIN.batch_size)
                )
                self.assertEqual(metrics.optimizer_samples, 2 * first["experiences"])
                self.assertGreater(metrics.transition_samples, 0)
                self.assertGreater(metrics.hidden_places, 0)
                self.assertGreater(metrics.mean_gradient_norm, 0.0)
                self.assertFalse(torch.equal(before, pool.flat))
                self.assertTrue(all(p.grad is None for p in model.parameters()))
                # The processes play the changed parameters: were anything they
                # hold left over from before, the check of each recorded action
                # against the model would refuse these games.
                second = pool.collect(jobs[:4], keep=0)
                self.assertEqual(second["games"], 4)
                self.assertEqual(second["kept"], [])
                again = pool.train(optimizer, rng=rng, target_kl=1e9)
                self.assertEqual(again.collected_experiences, second["experiences"])
                # Against itself both seats are learnt from; against an
                # earlier version or the bot, one.
                both = {"kind": "model", "sample": True, "train": True}
                earlier = {"kind": "model", "checkpoint": str(architecture), "sample": True}
                mixed = [
                    RolloutJob(MATCH, 300, (both, dict(both))),
                    RolloutJob(MATCH, 301, (both, earlier)),
                    RolloutJob(MATCH, 302, (earlier, both)),
                    RolloutJob(MATCH, 303, ({"kind": "heuristic"}, both)),
                ]
                third = pool.collect(mixed)
                self.assertEqual(third["failed"], 0)
                self.assertEqual(
                    {kind: tally["games"] for kind, tally in third["outcomes"].items()},
                    {"heuristic": 1, "league": 2},
                )
                seats = {e["seed"]: e["training_seats"] for e in third["kept"]}
                self.assertEqual(seats, {300: [0, 1], 301: [0], 302: [1], 303: [1]})
                decisions = sum(
                    step["decision"]["actor_seat"] in episode["training_seats"]
                    for episode in third["kept"]
                    for step in episode["steps"]
                )
                self.assertEqual(third["experiences"], decisions)
                self.assertEqual(
                    sum(len(e["steps"]) for e in third["kept"] if e["seed"] == 300),
                    sum(
                        step["decision"]["actor_seat"] in (0, 1)
                        for e in third["kept"] if e["seed"] == 300
                        for step in e["steps"]
                    ),
                )
                pool.train(optimizer, rng=rng, target_kl=1e9)
                # The same games played by one process with the same parameters.
                seen = play_episode(
                    env,
                    [
                        ModelPolicy(
                            model, Tensorizer(catalog, MODEL), device="cpu",
                            sample=True, seed=0,
                        ),
                        HeuristicPolicy(),
                    ],
                    MATCH,
                    7,
                )
                self.assertTrue(seen["steps"])
            finally:
                pool.close()
            self.assertFalse(any(process.is_alive() for process in pool.processes))


if __name__ == "__main__":
    unittest.main()
