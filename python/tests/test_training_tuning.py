import unittest
import sqlite3
import tempfile
import gzip
import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch
from hearth_env.training.expert_pool import label_pool, pool_budget, select_candidates, validate_candidate_parents
from hearth_env.training.teacher import TeacherQueue
from hearth_env.training.tuning import sha, validate_labels
from hearth_env.training.tuning import read_labels
from hearth_env.training.expansion import prepare as prepare_expansion, reserve_new_parents


class TuningBoundaryTest(unittest.TestCase):
    def test_expansion_validation_is_parent_based_and_answer_independent(self):
        rows = [dict(key=str(i), sample=dict(split='train', parent_seed=i),
                     answer=dict(label=dict(action_index=0))) for i in range(100)]
        reserved = reserve_new_parents(rows)
        alternate = deepcopy(rows[::-1])
        for row in alternate:
            row['answer']['label']['action_index'] = 9
        self.assertEqual({r['key']: r['sample']['split'] for r in reserved},
                         {r['key']: r['sample']['split'] for r in reserve_new_parents(alternate)})
        self.assertEqual({r['sample']['split'] for r in reserved}, {'train', 'validation'})
        self.assertTrue(all(r['sample']['split'] == 'train' for r in rows))
        with self.assertRaisesRegex(ValueError, 'independent training parents'):
            reserve_new_parents([rows[0], rows[0]])

    def test_expansion_freezes_shared_labels_and_keeps_validation_out_of_replay(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            source, pool, target = [root / name for name in ('source', 'pool', 'expanded')]
            source.mkdir(); pool.mkdir()
            def row(index, split='train'):
                return dict(key=str(index), sample=dict(split=split, parent_seed=index,
                            decision={'actions': [{'kind': 'end_turn'}]}, self_deck=[]),
                            answer=dict(label=dict(action_index=0, acceptable_actions=[0])), prior_uses=0)
            def write_labels(path, rows):
                with gzip.open(path, 'wt') as output:
                    for item in rows:
                        output.write(json.dumps(item) + '\n')
            (source / 'origin.pt').write_bytes(b'frozen-checkpoint')
            (source / 'splits.json').write_text('{}')
            write_labels(source / 'labels.jsonl.gz', [row(1000), row(1001, 'validation')])
            original_plan = dict(origin_sha256=sha(source / 'origin.pt'),
                                 labels_sha256=sha(source / 'labels.jsonl.gz'),
                                 split_manifest=str(source / 'splits.json'),
                                 split_manifest_sha256=sha(source / 'splits.json'))
            (source / 'plan.json').write_text(json.dumps(original_plan))
            (pool / 'candidates.jsonl.gz').write_bytes(b'candidate-identity')
            write_labels(pool / 'labels.jsonl.gz', [row(i) for i in range(100)])
            (pool / 'manifest.json').write_text(json.dumps(dict(
                actor_sha256=original_plan['origin_sha256'],
                tuning_plan_sha256=sha(source / 'plan.json'),
                candidates_sha256=sha(pool / 'candidates.jsonl.gz'))))
            result = dict(labels_exported=True, labels_sha256=sha(pool / 'labels.jsonl.gz'),
                          labelled_decisions=100, teacher=dict(states={'validated': 100}, calls=100))
            (pool / 'label-result.json').write_text(json.dumps(result))
            prepare_expansion(target, source, [pool])
            plan = json.loads((target / 'plan.json').read_text())
            self.assertEqual(plan['shared_new_teacher_calls'], 100)
            legacy = read_labels(target, expert_source='legacy')
            mixed = read_labels(target)
            fresh = read_labels(target, expert_source='expanded')
            self.assertEqual([k for k, _ in legacy['train']], ['1000'])
            self.assertEqual(len(mixed['train']), len(fresh['train']) + 1)
            self.assertEqual([k for k, _ in mixed['validation']], [k for k, _ in legacy['validation']])
            self.assertFalse({k for k, _ in mixed['train']} & {k for k, _ in mixed['validation']})
            self.assertEqual(json.loads((source / 'plan.json').read_text()), original_plan)
            result['teacher']['states']['pending'] = 1
            (pool / 'label-result.json').write_text(json.dumps(result))
            with self.assertRaisesRegex(ValueError, 'finish the label pool'):
                prepare_expansion(root / 'unfinished', source, [pool])
            self.assertFalse((root / 'unfinished').exists())

    def test_expansion_rejects_previously_collected_parent_games(self):
        candidate = {'sample': {'split': 'train', 'parent_seed': 12}}
        validate_candidate_parents([candidate], previous=[11])
        with self.assertRaisesRegex(ValueError, 'parent overlaps'):
            validate_candidate_parents([candidate], previous=[12])
        with self.assertRaisesRegex(ValueError, 'parent overlaps'):
            validate_candidate_parents([candidate, candidate])

    def test_label_pool_resume_spends_only_newly_available_calls(self):
        with tempfile.TemporaryDirectory() as root:
            origin, pool, tuning = [Path(root) / name for name in ('origin', 'pool', 'tuning')]
            pool.mkdir(); tuning.mkdir()
            for name in ('adaptive', 'audit', 'validation'):
                db_path = origin / 'teacher' / name / 'requests.sqlite3'
                db_path.parent.mkdir(parents=True)
                with sqlite3.connect(db_path) as db:
                    db.execute('CREATE TABLE requests (attempts INTEGER)')
                    db.execute('INSERT INTO requests VALUES (1)')
            (tuning / 'plan.json').write_text(json.dumps(dict(origin=str(origin))))
            with gzip.open(pool / 'candidates.jsonl.gz', 'wt') as output:
                for index in range(3):
                    output.write(json.dumps(dict(request={'id': index}, sample={'split': 'train', 'parent_seed': index})) + '\n')
            (pool / 'manifest.json').write_text(json.dumps(dict(
                candidates_sha256=sha(pool / 'candidates.jsonl.gz'),
                tuning_plan_sha256=sha(tuning / 'plan.json'))))
            def local_queue(*args, **kwargs):
                queue = TeacherQueue(*args, **kwargs)
                # Exercise real queue accounting and threads, never the transport.
                queue._call = lambda row: dict(label={'action_index': 0, 'acceptable_actions': [0]}, usage={})
                return queue
            with patch('hearth_env.training.expert_pool.TeacherQueue', local_queue):
                label_pool(pool, tuning, 5, 1)
                first = json.loads((pool / 'label-result.json').read_text())
                self.assertEqual((first['cumulative_calls'], first['labelled_decisions']), (5, 2))
                label_pool(pool, tuning, 6, 1)
                second = json.loads((pool / 'label-result.json').read_text())
                self.assertEqual((second['cumulative_calls'], second['labelled_decisions']), (6, 3))
                self.assertEqual(sha(pool / 'labels.jsonl.gz'), second['labels_sha256'])

    def test_shared_budget_counts_prior_pools_and_retries_without_reset_on_resume(self):
        with tempfile.TemporaryDirectory() as root:
            origin, one, two = [Path(root) / name for name in ('origin', 'one', 'two')]
            def database(path, attempts):
                path.parent.mkdir(parents=True, exist_ok=True)
                with sqlite3.connect(path) as db:
                    db.execute('CREATE TABLE requests (attempts INTEGER)')
                    db.executemany('INSERT INTO requests VALUES (?)', [(n,) for n in attempts])
            database(origin / 'teacher/adaptive/requests.sqlite3', [2, 1])
            database(origin / 'teacher/validation/requests.sqlite3', [1])
            database(one / 'teacher/requests.sqlite3', [3])
            database(two / 'teacher/requests.sqlite3', [1])
            # Four original calls + three in another pool leave a total of three
            # for this pool; its already-used call must not be granted again.
            self.assertEqual(pool_budget(origin, two, 10, [one, two]), (3, 7))
            with self.assertRaisesRegex(ValueError, 'no remaining calls'):
                pool_budget(origin, two, 8, [one, two])

    def test_parallel_teacher_workers_stop_at_shared_cap_with_a_failed_attempt(self):
        with tempfile.TemporaryDirectory() as root:
            origin, pool, tuning = [Path(root) / name for name in ('origin', 'pool', 'tuning')]
            pool.mkdir(); tuning.mkdir()
            for name in ('adaptive', 'audit', 'validation'):
                path = origin / 'teacher' / name / 'requests.sqlite3'
                path.parent.mkdir(parents=True)
                with sqlite3.connect(path) as db:
                    db.execute('CREATE TABLE requests (attempts INTEGER)')
                    db.execute('INSERT INTO requests VALUES (1)')
            (tuning / 'plan.json').write_text(json.dumps(dict(origin=str(origin))))
            with gzip.open(pool / 'candidates.jsonl.gz', 'wt') as output:
                for index in range(8):
                    output.write(json.dumps(dict(request={'id': index},
                        sample={'split': 'train', 'parent_seed': index})) + '\n')
            (pool / 'manifest.json').write_text(json.dumps(dict(
                candidates_sha256=sha(pool / 'candidates.jsonl.gz'),
                tuning_plan_sha256=sha(tuning / 'plan.json'))))

            def local_queue(*args, **kwargs):
                queue = TeacherQueue(*args, **kwargs)
                def call(row):
                    if json.loads(row['request'])['id'] == 0 and row['attempts'] == 0:
                        raise RuntimeError('simulated_transient_failure')
                    return dict(label={'action_index': 0, 'acceptable_actions': [0]}, usage={})
                queue._call = call  # Real SQLite claims and eight threads; no network transport.
                return queue

            with patch('hearth_env.training.expert_pool.TeacherQueue', local_queue):
                label_pool(pool, tuning, 6, 8)
                result = json.loads((pool / 'label-result.json').read_text())
                self.assertEqual(result['cumulative_calls'], 6)
                self.assertEqual(result['teacher']['calls'], 3)
                self.assertEqual(result['labelled_decisions'], 2)
                self.assertTrue(result['labels_exported'])
                with self.assertRaisesRegex(ValueError, 'no remaining calls'):
                    label_pool(pool, tuning, 6, 8)
                with sqlite3.connect(pool / 'teacher/requests.sqlite3') as db:
                    self.assertEqual(db.execute('SELECT SUM(attempts) FROM requests').fetchone()[0], 3)

    def test_candidates_are_distinct_training_parents_with_whole_game_exclusion(self):
        episode = dict(seed=1, split='train', match_config={'decks': [[], []]}, steps=[
            dict(decision={'actor_seat': 0, 'actions': [{'kind': 'attack'}],
                           'observation': {'self_player': {'class': 'mage'}}},
                 action_index=0, teacher_request={'request_id': 'example'}, query={'entropy': .5})])
        other = deepcopy(episode)
        other['seed'] = 2
        other['match_config']['decks'][1] = ['CS2_172']
        selected, _ = select_candidates([episode, deepcopy(episode), other], 'actor.pt')
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]['sample']['parent_seed'], 1)
        for split in ('validation', 'test'):
            with self.assertRaisesRegex(ValueError, 'training parents only'):
                select_candidates([dict(episode, split=split)], 'actor.pt')

    def test_expert_game_cannot_cross_splits_or_contain_holdout_cards(self):
        train = dict(key='a', sample=dict(split='train', parent_seed=1, self_deck=[]))
        val = dict(key='b', sample=dict(split='validation', parent_seed=2, self_deck=['CS2_172']))
        validate_labels([train, val])
        with self.assertRaisesRegex(ValueError, 'parent game crosses'):
            validate_labels([train, dict(val, sample=dict(val['sample'], parent_seed=1))])
        with self.assertRaisesRegex(ValueError, 'holdout card'):
            validate_labels([dict(train, sample=dict(train['sample'], self_deck=['CS2_172']))])
        with self.assertRaisesRegex(ValueError, 'duplicate expert key'):
            validate_labels([train, train])
        with self.assertRaisesRegex(ValueError, 'invalid expert split'):
            validate_labels([dict(val, sample=dict(val['sample'], split='test'))])


if __name__ == '__main__':
    unittest.main()
