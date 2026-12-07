"""Measure fitting and generalization on a frozen expanded expert dataset.

Two fixed learning rates, 16 supervised epochs, no teacher calls or PPO games.
Each assessment preserves the complete checkpoint before playing any games.
"""
from __future__ import annotations

import argparse
import fcntl
import json
from pathlib import Path
import random
import shutil
import time

import torch
from hearth_env import HearthEnv
from .adaptive import evaluate, label_metrics
from .catalog import CardCatalog
from .checkpoint import load_checkpoint, save_checkpoint
from .config import TrainConfig
from .learn import train_batch
from .rollout import ParallelCollector
from .tensorize import Tensorizer
from .tuning import read_label_rows, read_labels, sha, write_json


def prepare(directory, source):
    source = source.resolve()
    dataset = json.loads((source / 'plan.json').read_text())
    labels = read_labels(source)
    if sha(source / 'labels.jsonl.gz') != dataset['labels_sha256']:
        raise ValueError('dataset changed')
    directory.mkdir(parents=True, exist_ok=False)
    write_json(directory / 'plan.json', dict(source=str(source), source_plan_sha256=sha(source / 'plan.json'),
        origin_sha256=dataset['origin_sha256'], labels_sha256=dataset['labels_sha256'],
        learning_rates={'lr3e5': 3e-5, 'lr1e4': 1e-4}, epochs=16, assess_epochs=[4, 16],
        seed=dataset['seed'], batch_size=64, weight_decay=.01,
        counts={s: len(rows) for s, rows in labels.items()}, teacher_calls=0, ppo_training_games=0,
        implementation_sha256=sha(__file__),
        notes=['Same frozen origin weights and Adam moments as the joint-training arms.',
               'model.train dropout enabled during supervised updates.',
               'Every training label is used once per epoch; validation labels are never optimized.',
               'Both learning rates run all 16 epochs regardless of short assessment scores.',
               'Development panels only; this is a fitting diagnostic, not matched PPO training.']))


def run(directory, name, workers):
    torch.set_num_threads(1)
    plan = json.loads((directory / 'plan.json').read_text())
    source = Path(plan['source'])
    for path, expected in ((source / 'plan.json', plan['source_plan_sha256']),
                           (source / 'origin.pt', plan['origin_sha256']),
                           (source / 'labels.jsonl.gz', plan['labels_sha256'])):
        if sha(path) != expected:
            raise ValueError(f'frozen input changed: {path}')
    if sha(__file__) != plan['implementation_sha256']:
        raise ValueError('fitting implementation changed')
    dataset = json.loads((source / 'plan.json').read_text())
    folder = directory / name
    folder.mkdir(exist_ok=True)
    with (folder / 'run.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        config = TrainConfig(device='cpu', amp=False, seed=plan['seed'], batch_size=plan['batch_size'],
                             bc_learning_rate=plan['learning_rates'][name], weight_decay=plan['weight_decay'])
        env = HearthEnv('data', dataset['panels']['screen']['train'][0], history_limit=96)
        catalog = CardCatalog.build(env.card_catalog, env.pack_hash)
        latest = folder / 'latest.pt'
        model, payload = load_checkpoint(latest if latest.exists() else source / 'origin.pt', catalog, strict_pack=True)
        epoch = payload.get('expert_fit_epoch', 0)
        if latest.exists() and (payload.get('expert_fit_plan_sha256') != sha(directory / 'plan.json')
                                or payload.get('expert_fit_name') != name
                                or not 1 <= epoch <= plan['epochs']):
            raise ValueError('fitting resume plan changed')
        optimizer = torch.optim.AdamW(model.parameters(), lr=config.bc_learning_rate, weight_decay=config.weight_decay)
        optimizer.load_state_dict(payload['optimizer'])
        for group in optimizer.param_groups:
            group.update(lr=config.bc_learning_rate, weight_decay=config.weight_decay)
        torch.set_rng_state(payload['torch_rng'])
        rng = random.Random(plan['seed'])
        if epoch:
            rng.setstate(payload['expert_fit_rng'])
        labels = read_labels(source)
        training = [sample for _, sample in labels['train']]
        keyed = {key: sample for values in labels.values() for key, sample in values}
        groups = {}
        for row in read_label_rows(source):
            group = row.get('expert_origin', 'legacy') + '_' + row['sample']['split']
            groups.setdefault(group, []).append(keyed[row['key']])
        tensorizer = Tensorizer(catalog, model.config)
        collector = ParallelCollector('data', env.match_config, workers=workers, history_limit=96,
                                      failure_dir=folder / 'failures')
        try:
            while True:
                if epoch in plan['assess_epochs']:
                    frozen = folder / f'epoch-{epoch:06d}.pt'
                    if not frozen.exists():
                        temporary = frozen.with_suffix('.pt.tmp')
                        shutil.copy2(latest, temporary)
                        temporary.replace(frozen)
                    if sha(frozen) != sha(latest):
                        raise ValueError('fitting assessment weights changed')
                    result_path = folder / f'evaluation-{epoch:06d}.json'
                    if result_path.exists():
                        if json.loads(result_path.read_text())['checkpoint_sha256'] != sha(frozen):
                            raise ValueError('fitting assessment refers to different weights')
                    else:
                        fitted = {g: label_metrics(model, tensorizer, samples) for g, samples in groups.items()}
                        stage = 'confirm' if epoch == plan['epochs'] else 'screen'
                        offset = 10**8 if stage == 'confirm' else 0
                        evaluations = {}
                        for i, (split, matches) in enumerate(dataset['panels'][stage].items()):
                            result = evaluate(collector, env, frozen, matches,
                                7*10**12 + plan['seed'] + offset + i*10**6,
                                episode_path=folder / f'evaluation-{epoch:06d}-{split}.jsonl.gz')
                            if not result['valid'] or result['health']['errors']:
                                raise ValueError('invalid fitting evaluation')
                            evaluations[split] = result
                        write_json(result_path, dict(name=name, epoch=epoch, label_groups=fitted,
                            evaluations=evaluations, checkpoint=str(frozen), checkpoint_sha256=sha(frozen),
                            expert_presentations=epoch*len(training), per_training_label_uses=epoch,
                            learning_rate=config.bc_learning_rate, teacher_calls=0, ppo_training_games=0))
                if epoch == plan['epochs']:
                    break
                started = time.monotonic()
                model.train()
                indices = list(range(len(training)))
                rng.shuffle(indices)
                loss_sum = 0.
                for start in range(0, len(indices), config.batch_size):
                    chunk = [training[i] for i in indices[start:start+config.batch_size]]
                    metrics = train_batch(model, optimizer, tensorizer, chunk, config, 'cpu', behavior_clone=True)
                    loss_sum += metrics.loss * len(chunk)
                epoch += 1
                write_json(folder / f'metrics-{epoch:06d}.json', dict(epoch=epoch,
                    expert_presentations=epoch*len(training), per_training_label_uses=epoch,
                    online_training_loss=loss_sum/len(training), seconds=time.monotonic()-started))
                save_checkpoint(latest, model, catalog, optimizer=optimizer, step=epoch*len(training),
                    phase='expanded_expert_fit', extra_state=dict(expert_fit_epoch=epoch,
                    expert_fit_plan_sha256=sha(directory / 'plan.json'), expert_fit_name=name,
                    expert_fit_rng=rng.getstate(), torch_rng=torch.get_rng_state(),
                    expert_fit_training_keys=[key for key, _ in labels['train']], config=config.to_dict()))
                print(json.dumps(dict(name=name, epoch=epoch, loss=loss_sum/len(training))), flush=True)
        finally:
            collector.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('prepare', 'arm'))
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--source', type=Path)
    parser.add_argument('--name', choices=('lr3e5', 'lr1e4'))
    parser.add_argument('--workers', type=int, default=4)
    args = parser.parse_args()
    if args.workers < 1:
        parser.error('workers must be positive')
    if args.command == 'prepare':
        if args.source is None:
            parser.error('prepare needs --source')
        prepare(args.directory.resolve(), args.source)
    else:
        if args.name is None:
            parser.error('arm needs --name')
        run(args.directory.resolve(), args.name, args.workers)


if __name__ == '__main__':
    main()
