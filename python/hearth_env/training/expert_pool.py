"""Collect shared expert candidates; optionally label within a cumulative budget.

A shared pool avoids paying for the same expert data in every tuning branch.
Whole held-out-card games are excluded. At most one decision is admitted from
any parent game by default; 20% of parents use uniform sampling, the remainder
balance decision phases. The recorded legal choices define the phase, never
future rewards or privileged opponent information.
"""
from __future__ import annotations

import argparse
import fcntl
import gzip
import json
import random
import sqlite3
import time
from collections import Counter
from pathlib import Path

from .decks import Deck
from .manifests import load_split_paths
from .rollout import ParallelCollector, RolloutJob
from .study import HOLDOUT, scheduled_matches
from .teacher import TeacherQueue
from .trajectory import contains_excluded_cards, write_episodes
from .tuning import sha, write_json


def recorded_calls(path):
    path = Path(path).resolve()
    if not path.exists():
        return 0
    with sqlite3.connect(f'file:{path}?mode=ro', uri=True) as db:
        return db.execute('SELECT COALESCE(SUM(attempts),0) FROM requests').fetchone()[0]


def pool_budget(origin, pool, cumulative_limit, registered):
    """All retries count; the returned limit includes this pool's past calls."""
    old = sum(recorded_calls(origin / 'teacher' / name / 'requests.sqlite3')
              for name in ('adaptive', 'audit', 'validation'))
    other = sum(recorded_calls(Path(p) / 'teacher/requests.sqlite3')
                for p in registered if Path(p).resolve() != pool.resolve())
    limit = cumulative_limit - old - other
    if limit <= recorded_calls(pool / 'teacher/requests.sqlite3'):
        raise ValueError('cumulative teacher budget has no remaining calls')
    return limit, old + other


def validate_candidate_parents(candidates, previous=()):
    parents = set(previous)
    for row in candidates:
        sample = row['sample']
        if sample.get('split') != 'train' or 'parent_seed' not in sample:
            raise ValueError('candidate must identify a training parent')
        if sample['parent_seed'] in parents:
            raise ValueError('candidate parent overlaps another candidate or pool; use disjoint --start-game ranges')
        if contains_excluded_cards(row, frozenset(HOLDOUT)):
            raise ValueError('candidate contains a holdout card')
        parents.add(sample['parent_seed'])


def label_pool(directory, tuning_directory, cumulative_limit, workers):
    """Call only after the user has authorized the supplied cumulative limit."""
    manifest = json.loads((directory / 'manifest.json').read_text())
    if sha(directory / 'candidates.jsonl.gz') != manifest['candidates_sha256']:
        raise ValueError('candidate pool changed')
    plan = json.loads((tuning_directory / 'plan.json').read_text())
    if sha(tuning_directory / 'plan.json') != manifest['tuning_plan_sha256']:
        raise ValueError('candidate provenance changed')
    origin = Path(plan['origin'])
    if any(not (origin / 'teacher' / name / 'requests.sqlite3').exists()
           for name in ('adaptive', 'audit', 'validation')):
        raise ValueError('original teacher accounting database is missing')
    # The old runner holds run.lock while it can spend its original budget.
    # This lock plus a shared expansion ledger prevents concurrent double spend.
    with (origin / 'run.lock').open('a') as old_lock, (origin / 'teacher-expansion.lock').open('a') as lock:
        fcntl.flock(old_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ledger_path = origin / 'teacher-expansions.json'
        registered = json.loads(ledger_path.read_text()) if ledger_path.exists() else []
        registered = sorted({str(Path(p).resolve()) for p in registered} | {str(directory.resolve())})
        budget, prior_other_calls = pool_budget(origin, directory, cumulative_limit, registered)
        write_json(ledger_path, registered)
        write_json(directory / 'label-plan.json', dict(cumulative_limit=cumulative_limit,
                   prior_and_other_calls=prior_other_calls, pool_total_call_limit=budget,
                   model='gpt-5.6-terra', workers=workers,
                   notes=['All attempts, including failed attempts and retries, consume budget.',
                          'Answers belong to one shared pool, not to individual sweep branches.']))
        queue = TeacherQueue(directory / 'teacher', budget=budget, workers=workers, max_pending=64)
        with gzip.open(directory / 'candidates.jsonl.gz', 'rt') as source:
            candidates = [json.loads(line) for line in source]
        previous_parents = set()
        for pool in registered:
            path = Path(pool) / 'teacher/requests.sqlite3'
            if Path(pool).resolve() == directory.resolve() or not path.exists():
                continue
            with sqlite3.connect(f'file:{path.resolve()}?mode=ro', uri=True) as db:
                previous_parents.update(json.loads(row[0])['parent_seed']
                                        for row in db.execute('SELECT sample FROM requests'))
        validate_candidate_parents(candidates, previous_parents)
        index = 0
        queue.start()
        try:
            last_report = 0.
            while not queue.stop.is_set():
                summary = queue.summary()
                if summary['calls'] >= budget:
                    break
                while index < len(candidates):
                    row = candidates[index]
                    _, status = queue.submit(row['request'], row['sample'])
                    if status == 'budget_or_capacity':
                        break
                    index += 1
                summary = queue.summary()
                pending = sum(summary['states'].get(s, 0) for s in ('pending', 'running'))
                if index == len(candidates) and not pending:
                    break
                if time.monotonic() - last_report > 30:
                    print(json.dumps(dict(submitted=index, cumulative_calls=prior_other_calls+summary['calls'],
                                          teacher=summary)), flush=True)
                    last_report = time.monotonic()
                time.sleep(1)
        finally:
            queue.close()
            summary = queue.summary()
            write_json(directory / 'label-result.json', dict(cumulative_calls=prior_other_calls+summary['calls'],
                       cumulative_limit=cumulative_limit, teacher=summary, labels_exported=False))
        rows = []
        with queue.connection() as db:
            for row in db.execute("SELECT key,sample,answer FROM requests WHERE status='validated' ORDER BY key"):
                rows.append(dict(key=row['key'], sample=json.loads(row['sample']),
                                 answer=json.loads(row['answer']), queue='shared_expert_pool', prior_uses=0))
        temporary = directory / 'labels.jsonl.gz.tmp'
        with gzip.open(temporary, 'wt') as output:
            for row in rows:
                output.write(json.dumps(row) + '\n')
        temporary.replace(directory / 'labels.jsonl.gz')
        write_json(directory / 'label-result.json', dict(cumulative_calls=prior_other_calls+summary['calls'],
                   cumulative_limit=cumulative_limit, teacher=summary, labels_exported=True,
                   labelled_decisions=len(rows), labels_sha256=sha(directory / 'labels.jsonl.gz')))


def phase(decision):
    kinds = {a['kind'] for a in decision['actions']} - {'end_turn', 'concede'}
    if 'mulligan' in kinds:
        return 'mulligan'
    if 'choose' in kinds:
        return 'choice'
    if 'attack' in kinds:
        return 'mixed' if kinds - {'attack'} else 'combat'
    return 'development'


def select_candidates(episodes, checkpoint, *, seed=20260909):
    rng = random.Random(seed)
    episodes = list(episodes)
    rng.shuffle(episodes)
    counts, classes = Counter(), Counter()
    weights = dict(mulligan=.10, choice=.10, mixed=.30, combat=.25, development=.25)
    selected = []
    seen_parents = set()
    for episode in episodes:
        if episode.get('split') != 'train' or episode.get('held_out_evaluation'):
            raise ValueError('expert pool accepts training parents only')
        if episode.get('error') or episode.get('truncated') or contains_excluded_cards(episode, frozenset(HOLDOUT)):
            continue
        if episode['seed'] in seen_parents:
            continue
        candidates = [step for step in episode['steps'] if 'teacher_request' in step]
        if not candidates:
            continue
        rng.shuffle(candidates)
        uniform = len(selected) % 5 == 0
        if not uniform:
            candidates.sort(key=lambda s: (counts[phase(s['decision'])] / weights[phase(s['decision'])],
                                           -s['query'].get('entropy', 0)))
        step = candidates[0]
        decision = step['decision']
        category = phase(decision)
        card_class = decision['observation']['self_player']['class']
        sample = dict(decision=decision, self_deck=episode['match_config']['decks'][decision['actor_seat']],
                      split='train', parent_seed=episode['seed'], actor_checkpoint=str(checkpoint),
                      actor_iteration=1000, student_action=step['action_index'],
                      query=dict(step['query'], collection='shared_expert_pool', phase=category,
                                 admission='uniform_parent' if uniform else 'phase_coverage'))
        selected.append(dict(request=step['teacher_request'], sample=sample))
        seen_parents.add(episode['seed'])
        counts[category] += 1
        classes[card_class] += 1
    return selected, dict(phases=dict(counts), classes=dict(classes))


def collect(directory, tuning_directory, games, workers, *, start_game=0, seed=20260909):
    directory.mkdir(parents=True, exist_ok=False)
    plan = json.loads((tuning_directory / 'plan.json').read_text())
    checkpoint = (tuning_directory / 'origin.pt').resolve()
    if sha(checkpoint) != plan['origin_sha256']:
        raise ValueError('frozen actor changed')
    decks = [Deck.from_file(p) for p in load_split_paths(plan['split_manifest'], 'train')]
    matches = scheduled_matches(decks, start_game + games, seed + 901)[start_game:]
    collector = ParallelCollector('data', matches[0], workers=workers, history_limit=96,
                                  failure_dir=directory / 'failures')
    all_episodes = []
    try:
        for start in range(0, games, 32):
            jobs = []
            for i, match in enumerate(matches[start:start+32], start):
                specs = [dict(kind='heuristic'), dict(kind='heuristic')]
                specs[(start_game + i) % 2] = dict(kind='model', checkpoint=str(checkpoint), sample=True)
                jobs.append(RolloutJob(match, 8*10**12 + seed + start_game + i, tuple(specs),
                                       teacher_candidates=8, uniform_queries=True))
            episodes = collector.collect(jobs)
            for episode in episodes:
                episode.update(source='expert_candidate_collection', split='train', training_seats=[])
            write_episodes(directory / f'parents-{start:06d}.jsonl.gz', episodes, append=False)
            all_episodes.extend(episodes)
            print(json.dumps(dict(collected=len(all_episodes), target=games)), flush=True)
    finally:
        collector.close()
    candidates, coverage = select_candidates(all_episodes, checkpoint, seed=seed+start_game)
    with gzip.open(directory / 'candidates.jsonl.gz', 'wt') as output:
        for candidate in candidates:
            output.write(json.dumps(candidate) + '\n')
    write_json(directory / 'manifest.json', dict(teacher_calls=0, labelled_decisions=0,
               candidate_decisions=len(candidates), games=games, seed=seed, start_game=start_game,
               independent_parents=len({c['sample']['parent_seed'] for c in candidates}),
               excluded_parents=sum(contains_excluded_cards(e, frozenset(HOLDOUT)) for e in all_episodes),
               coverage=coverage, actor_sha256=sha(checkpoint),
               candidates_sha256=sha(directory / 'candidates.jsonl.gz'),
               tuning_plan_sha256=sha(tuning_directory / 'plan.json'),
               notes=['These are unlabelled candidates, not expert answers.',
                      'No validation/test games or bot action labels are used.',
                      'Decision phase balancing is best-effort within available candidates.']))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--tuning-directory', type=Path, required=True)
    parser.add_argument('--games', type=int, default=256)
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--seed', type=int, default=20260909)
    parser.add_argument('--start-game', type=int, default=0, help='use disjoint ranges when expanding an existing pool')
    parser.add_argument('--label', action='store_true', help='make real teacher calls; requires an authorized cumulative limit')
    parser.add_argument('--cumulative-limit', type=int)
    args = parser.parse_args()
    if args.games < 1 or args.workers < 1 or args.start_game < 0:
        parser.error('games and workers must be positive; start-game must be nonnegative')
    if args.label:
        if args.cumulative_limit is None or args.cumulative_limit <= 0:
            parser.error('--label requires a positive, user-authorized --cumulative-limit')
        label_pool(args.directory.resolve(), args.tuning_directory.resolve(), args.cumulative_limit, args.workers)
    else:
        collect(args.directory.resolve(), args.tuning_directory.resolve(), args.games, args.workers,
                start_game=args.start_game, seed=args.seed)


if __name__ == '__main__':
    main()
