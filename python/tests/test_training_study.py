import json
import random
import sqlite3
import tempfile
import unittest
from collections import Counter
from dataclasses import replace
from pathlib import Path

from hearth_env.training.adaptive import deck_paths
from hearth_env.training.decks import Deck
from hearth_env.training.expert_replay import ExpertReplay
from hearth_env.training.manifests import archetype_labels
from hearth_env.training.study import (
    HOLDOUT,
    prune_validation_coverage,
    refresh_queues,
    scheduled_matches,
    submit_candidates,
)
from hearth_env.training.study_report import comparison, paired_difference
from hearth_env.training.teacher import TeacherQueue
from hearth_env.training.trajectory import TrainingSample

ROOT = Path(__file__).parents[2]


class TrainingStudyTest(unittest.TestCase):
    def test_comparison_checks_recorded_evaluation_engine_after_migration(self):
        with tempfile.TemporaryDirectory() as directory:
            roots = [Path(directory) / name for name in ("treatment", "control")]
            manifest = {
                "engine_build": "old",
                "pack_hash": "pack",
                "eval_seed": 1,
                "holdout_cards": [],
                "arguments": {"seed": 1, "episodes": 32, "batch_size": 32},
            }
            evaluation = {"iteration": 100, "teacher": {"calls": 0}, "evaluations": {}}
            for root in roots:
                root.mkdir()
                (root / "manifest.json").write_text(json.dumps(manifest))
                (root / "evaluation_matches.json").write_text("{}")
                (root / "evaluation-000100.json").write_text(json.dumps(evaluation))
            migrated = {**manifest, "engine_build": "new", "original_engine_build": "old"}
            (roots[0] / "manifest.json").write_text(json.dumps(migrated))
            self.assertEqual(comparison(*roots)["points"][0]["engine_build"], "old")
            evaluation["engine_build"] = "new"
            (roots[0] / "evaluation-000100.json").write_text(json.dumps(evaluation))
            with self.assertRaisesRegex(ValueError, "evaluation engines differ"):
                comparison(*roots)

    def test_teacher_release_paces_calls_without_expiring_running_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            queue = TeacherQueue(directory, budget=5)
            queue.release(1)
            first, _ = queue.submit({"id": 1}, {"actor_iteration": 0}, priority=10)
            recent, _ = queue.submit({"id": 2}, {"actor_iteration": 8})
            expired, _ = queue.submit({"id": 3}, {"actor_iteration": 0})
            self.assertEqual(queue._claim()["key"], first)
            self.assertEqual(queue.retire_before(5), 1)
            self.assertEqual(queue.result(first)[0], "running")
            self.assertEqual(queue.result(expired)[0], "expired")
            self.assertIsNone(queue._claim())
            self.assertEqual(queue.result(recent)[0], "pending")
            key, status = queue.submit({"id": 3}, {"actor_iteration": 9})
            self.assertEqual((key, status), (expired, "submitted"))
            queue.release(2)
            self.assertIsNotNone(queue._claim())
            self.assertIsNone(queue._claim())
            self.assertEqual(queue.summary()["calls"], 2)

    def test_training_query_budget_spans_the_full_training_horizon(self):
        class Queue:
            def __init__(self, budget):
                self.budget = budget

            def release(self, n):
                self.limit = n

            def retire_before(self, n):
                self.cutoff = n

        queues = {"adaptive": Queue(600), "audit": Queue(300), "validation": Queue(100)}
        limits = []
        for iteration in (0, 99, 499, 999):
            refresh_queues(queues, iteration, 1000)
            limits.append(queues["adaptive"].limit)
            self.assertEqual(queues["validation"].limit, 100)
        self.assertEqual(limits, [150, 195, 375, 600])
        self.assertEqual(queues["audit"].limit, 300)

    def test_small_standalone_batches_do_not_spend_supervision_budget(self):
        replay = ExpertReplay(seed=1)
        replay.add(self.samples(3))
        state = replay.state()
        self.assertEqual(replay.take(32, require_full=True), [])
        self.assertEqual(replay.state(), state)
        self.assertEqual(len(replay.take(3, require_full=True)), 3)

    def test_validation_requests_do_not_mutate_training_novelty_or_rng(self):
        class Queue:
            def submit(self, request, sample, **kwargs):
                self.sample = sample
                return "key", "submitted"

        queue = Queue()
        coverage = {"existing": 7}
        rng = random.Random(1)
        state = rng.getstate()
        episode = {
            "seed": 11,
            "match_config": {"decks": [[], []]},
            "steps": [
                {
                    "decision": {
                        "actor_seat": 0,
                        "observation": {
                            "self_player": {"class": "mage"},
                            "entities": [],
                        },
                    },
                    "query": {"entropy": 1.0, "reason": "uniform_audit"},
                    "teacher_request": {},
                    "action_index": 0,
                }
            ],
        }
        submit_candidates(episode, queue, "initial.pt", "validation", coverage, rng)
        self.assertEqual(coverage, {"existing": 7})
        self.assertEqual(rng.getstate(), state)
        self.assertEqual(queue.sample["actor_iteration"], 0)

    def test_coverage_migration_only_removes_committed_validation_requests(self):
        signature = json.dumps(["mage", []])
        coverage = {signature: 3, "training_only": 2}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "requests.sqlite3"
            db = sqlite3.connect(path)
            db.execute("CREATE TABLE requests(sample TEXT)")
            for seed in (10, 20):
                sample = {
                    "parent_seed": seed,
                    "decision": {
                        "observation": {
                            "self_player": {"class": "mage"},
                            "entities": [],
                        }
                    },
                }
                db.execute("INSERT INTO requests VALUES(?)", (json.dumps(sample),))
            db.commit()
            db.close()
            prune_validation_coverage(coverage, path, 20)
        self.assertEqual(coverage, {signature: 2, "training_only": 2})

    def test_paired_difference_preserves_corresponding_groups(self):
        same = paired_difference([0.0, 0.5, 1.0], [0.0, 0.5, 1.0], resamples=100)
        self.assertEqual(same["ci95"], [0.0, 0.0])
        better = paired_difference([0.25, 0.5, 1.0], [0.0, 0.25, 0.75], resamples=100)
        self.assertEqual(better["ci95"], [0.25, 0.25])
        with self.assertRaises(ValueError):
            paired_difference([0.5], [0.0, 0.5])

    def samples(self, n):
        return [
            (str(i), TrainingSample({"actions": [{"kind": "end_turn"}]}, [], i, 0))
            for i in range(n)
        ]

    def test_expert_presentations_are_bounded_and_no_batch_duplicates(self):
        replay = ExpertReplay(max_uses=10)
        replay.add(self.samples(3))
        for _ in range(20):
            batch = replay.take(32)
            self.assertEqual(len({s.action_index for s in batch}), len(batch))
        self.assertEqual(replay.summary()["presentations"], 12)
        self.assertEqual(replay.summary()["max_uses"], 4)
        self.assertEqual(replay.take(100), [])

    def test_more_unique_evidence_increases_reuse_limit_with_hard_ceiling(self):
        replay = ExpertReplay(max_uses=8)
        replay.add(self.samples(1))
        for _ in range(10):
            replay.take(1)
        self.assertEqual(replay.current_limit, 4)
        replay.add(self.samples(100))
        self.assertEqual(replay.current_limit, 8)
        for _ in range(100):
            replay.take(100)
        self.assertEqual(replay.summary()["presentations"], 800)

    def test_replay_resume_preserves_budget_and_random_selection(self):
        one = ExpertReplay(max_uses=8, seed=19)
        labels = self.samples(32)
        one.add(labels)
        one.take(9)
        two = ExpertReplay(max_uses=8, state=one.state())
        two.add(labels)
        for _ in range(6):
            self.assertEqual(
                [s.action_index for s in one.take(7)],
                [s.action_index for s in two.take(7)],
            )
            self.assertEqual(one.summary(), two.summary())

    def test_matchmaking_is_class_balanced_and_independent_of_learning(self):
        decks = [
            Deck.from_file(p)
            for p in deck_paths(ROOT / "decks/frozen_throne", "regular")
            if not set(Deck.from_file(p).cards).intersection(HOLDOUT)
        ]
        first = scheduled_matches(decks, 72, 19)
        counts = Counter(m["classes"][0] for m in first)
        self.assertEqual(set(counts.values()), {8})
        self.assertEqual(len(counts), 9)
        self.assertEqual(first, scheduled_matches(decks, 72, 19))
        pairs = set()
        for seed in range(50):
            pairs.update(
                tuple(m["classes"]) for m in scheduled_matches(decks, 32, seed)
            )
        self.assertEqual(len(pairs), 81)

    def test_a_class_can_draw_its_archetype_before_its_deck(self):
        def deck(card_class, name, cards):
            return Deck(name=name, card_class=card_class, cards=tuple(cards), hero_power="")

        jade = [f"jade{i}" for i in range(30)]
        token = [f"token{i}" for i in range(30)]
        # Twenty players brought nearly the same list; one brought another deck.
        copies = [deck("druid", f"jade {i}", [*jade[:28], f"a{i}", f"b{i}"]) for i in range(20)]
        decks = [*copies, deck("druid", "token", token), deck("mage", "mage", jade)]
        labels = archetype_labels(decks)
        self.assertEqual(len(set(labels[:20])), 1)
        self.assertEqual(len(set(labels)), 3)

        def token_share(matches):
            druids = [m["decks"][0] for m in matches if m["classes"][0] == "druid"]
            return sum(cards == token for cards in druids) / len(druids)

        self.assertLess(token_share(scheduled_matches(decks, 2000, 7)), 0.1)
        share = token_share(scheduled_matches(decks, 2000, 7, labels))
        self.assertTrue(0.45 < share < 0.55, share)
        # Two lists of decks that share labels are paired alike, deck for deck.
        changed = [replace(d, cards=(*d.cards[:29], "other")) for d in decks]
        one = scheduled_matches(decks, 200, 3, labels)
        two = scheduled_matches(changed, 200, 3, labels)
        index = {d.cards: i for i, d in enumerate(decks)}
        again = {d.cards: i for i, d in enumerate(changed)}
        self.assertEqual(
            [[index[tuple(c)] for c in m["decks"]] for m in one],
            [[again[tuple(c)] for c in m["decks"]] for m in two],
        )


if __name__ == "__main__":
    unittest.main()
