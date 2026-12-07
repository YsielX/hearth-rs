import gzip
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import torch
from hearth_env import HearthEnv
from hearth_env.training.catalog import CardCatalog
from hearth_env.training.checkpoint import save_checkpoint
from hearth_env.training.config import ModelConfig
from hearth_env.training.decks import Deck, match_config
from hearth_env.training.expert_fit import prepare, run
from hearth_env.training.learn import train_batch
from hearth_env.training.model import HearthQNetwork
from hearth_env.training.tuning import sha, write_json


class ExpertFitResumeTest(unittest.TestCase):
    def test_interrupted_fit_preserves_optimizer_rng_validation_and_assessment(self):
        previous_threads = torch.get_num_threads()
        torch.set_num_threads(1)
        self.addCleanup(torch.set_num_threads, previous_threads)
        torch.manual_seed(17)
        deck = Deck('fit-test', 'mage', ('CS2_120',) * 30, 'HERO_08bp', unrestricted=True)
        match = match_config(deck, deck)
        env = HearthEnv(Path(__file__).parents[2] / 'data', match, history_limit=8)
        catalog = CardCatalog.build(env.card_catalog, env.pack_hash)
        model = HearthQNetwork(catalog, ModelConfig(hidden_dim=32, text_dim=16,
            transformer_layers=1, max_history=8, dropout=.1))
        optimizer = torch.optim.AdamW(model.parameters(), lr=3e-5, weight_decay=.01)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / 'source'; source.mkdir()
            save_checkpoint(source / 'origin.pt', model, catalog, optimizer=optimizer,
                            extra_state={'torch_rng': torch.get_rng_state()})
            rows = []
            for i in range(4):
                decision = env.reset(seed=100+i)
                action = next(j for j, a in enumerate(decision['actions']) if a['kind'] != 'concede')
                rows.append(dict(key=str(i), expert_origin='expanded', prior_uses=0,
                    sample=dict(split='train' if i < 2 else 'validation', parent_seed=100+i,
                                decision=decision, self_deck=list(deck.cards)),
                    answer=dict(label=dict(action_index=action, acceptable_actions=[action]))))
            with gzip.open(source / 'labels.jsonl.gz', 'wt') as stream:
                for row in rows:
                    stream.write(json.dumps(row) + '\n')
            write_json(source / 'plan.json', dict(seed=17, origin_sha256=sha(source / 'origin.pt'),
                labels_sha256=sha(source / 'labels.jsonl.gz'),
                panels={s: {'train': [match], 'validation': [match]} for s in ('screen', 'confirm')}))
            uninterrupted, resumed = root / 'full', root / 'resumed'
            for target in (uninterrupted, resumed):
                prepare(target, source)
                plan = json.loads((target / 'plan.json').read_text())
                plan.update(epochs=2, assess_epochs=[1, 2])
                write_json(target / 'plan.json', plan)
            fake_evaluation = {'valid': True, 'health': {'errors': 0}, 'score': .5, 'pair_scores': [.5]}
            with patch('hearth_env.training.expert_fit.ParallelCollector'), patch(
                    'hearth_env.training.expert_fit.evaluate', return_value=fake_evaluation) as evaluation:
                run(uninterrupted, 'lr3e5', 1)
                self.assertEqual(evaluation.call_count, 4)
                calls = 0
                def interrupted(*args, **kwargs):
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        raise RuntimeError('simulated interruption')
                    return train_batch(*args, **kwargs)
                with patch('hearth_env.training.expert_fit.train_batch', side_effect=interrupted):
                    with self.assertRaisesRegex(RuntimeError, 'simulated interruption'):
                        run(resumed, 'lr3e5', 1)
                first = resumed / 'lr3e5/epoch-000001.pt'
                first_sha = sha(first)
                run(resumed, 'lr3e5', 1)
                self.assertEqual(sha(first), first_sha)
                self.assertEqual(evaluation.call_count, 8)
                before = sha(resumed / 'lr3e5/latest.pt')
                run(resumed, 'lr3e5', 1)
                self.assertEqual(sha(resumed / 'lr3e5/latest.pt'), before)
                self.assertEqual(evaluation.call_count, 8)
            a = torch.load(uninterrupted / 'lr3e5/latest.pt', weights_only=False)
            b = torch.load(resumed / 'lr3e5/latest.pt', weights_only=False)
            for name in a['model']:
                self.assertTrue(torch.equal(a['model'][name], b['model'][name]), name)
            self.assertEqual(a['optimizer']['param_groups'], b['optimizer']['param_groups'])
            for key, state in a['optimizer']['state'].items():
                for field, value in state.items():
                    self.assertTrue(torch.equal(value, b['optimizer']['state'][key][field]))
            self.assertTrue(torch.equal(a['torch_rng'], b['torch_rng']))
            self.assertEqual(a['expert_fit_rng'], b['expert_fit_rng'])
            self.assertEqual(b['expert_fit_training_keys'], ['0', '1'])
            self.assertEqual(b['step'], 4)


if __name__ == '__main__':
    unittest.main()
