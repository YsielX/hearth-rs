"""Record one model-versus-bot game for ``hearth-cli replay``.

    python -m hearth_env.training.record --checkpoint runs/x/latest.pt \
        --deck decks/a.json --opponent-deck decks/b.json --seed 1 --output runs/game
    hearth-cli replay runs/game.replay.json --notes runs/game.notes.json --locale zhCN

The game itself is shown by the Rust CLI. This module only plays it and writes,
beside the engine replay, a note for each of the model's decisions: the
probability it gave its choice, the best alternatives and its estimate of the
position. The model plays greedily, as in evaluation.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import torch

from hearth_env import HearthEnv

from .catalog import CardCatalog
from .checkpoint import load_checkpoint
from .decks import Deck, match_config
from .distribution import policy_logits
from .interactive import card_names, describe_action
from .tensorize import Tensorizer, collate

_ENTITY_ID = re.compile(r"\[\d+\]")  # the env's ids are per viewer, not the engine's


@torch.no_grad()
def _note(model, tensorizer, decision, deck, names):
    batch = collate([tensorizer.encode(decision, deck)])
    logits, value = model.policy_value(batch)
    probabilities = torch.softmax(policy_logits(logits, batch)[0], dim=0)
    legal = {int(a["index"]): a for a in decision["actions"]}
    ranked = sorted(legal, key=lambda i: -float(probabilities[i]))
    choice = ranked[0]
    others = [
        f"{_ENTITY_ID.sub('', describe_action(decision, legal[i], names))} "
        f"{float(probabilities[i]):.0%}"
        for i in ranked[1:3]
        if float(probabilities[i]) >= 0.02
    ]
    text = f"模型：把握 {float(probabilities[choice]):.0%}"
    if others:
        text += "；其次：" + "、".join(others)
    return choice, f"{text}；{len(legal)} 个合法动作；局面评估 {float(value[0]):+.2f}"


def record(env, model, tensorizer, decks, names, *, seed, seat, config):
    """Play one game; return the per-command notes and the model's reward."""
    decision = env.reset(seed=seed, match_config=config)
    notes, transition = [], None
    while decision is not None:
        if int(decision["actor_seat"]) == seat:
            choice, note = _note(model, tensorizer, decision, decks[seat], names)
        else:
            choice, note = env.heuristic_action(decision["id"]), None
        notes.append(note)
        transition = env.step(choice)
        decision = transition["next"]
    return notes, float(transition["rewards"][seat]), bool(transition.get("truncated"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--deck", required=True, help="the model's deck")
    parser.add_argument("--opponent-deck", required=True, help="the Rust bot's deck")
    parser.add_argument("--output", required=True, help="path prefix for .replay.json and .notes.json")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--seat", type=int, choices=(0, 1), default=0, help="the model's seat")
    parser.add_argument("--data", default="data")
    parser.add_argument("--locale", default="zhCN", help="language of card names in the notes")
    parser.add_argument("--threads", type=int, default=2)
    args = parser.parse_args()
    torch.set_num_threads(args.threads)

    own, opponent = Deck.from_file(args.deck), Deck.from_file(args.opponent_deck)
    pair = [own, opponent] if args.seat == 0 else [opponent, own]
    config = match_config(*pair)
    env = HearthEnv(args.data, config, history_limit=96)
    catalog = CardCatalog.build(env.card_catalog, env.pack_hash)
    model, payload = load_checkpoint(Path(args.checkpoint), catalog, strict_pack=True)
    model.eval()
    notes, reward, truncated = record(
        env, model, Tensorizer(catalog, model.config), [d.cards for d in pair],
        card_names(env.card_catalog, args.locale), seed=args.seed, seat=args.seat, config=config,
    )
    replay = env.replay()
    if len(replay["commands"]) != len(notes):
        raise RuntimeError("the replay does not have one command per decision")
    outcome = "步数上限中止" if truncated else "模型获胜" if reward > 0 else "模型落败" if reward < 0 else "平局"
    side = lambda seat: f"P{seat + 1}"
    header = [
        f"{side(args.seat)} 是模型，{side(1 - args.seat)} 是 Normal bot。结果：{outcome}。",
        f"模型卡组：{own.name.strip()}（{own.strategy}）",
        f"对手卡组：{opponent.name.strip()}（{opponent.strategy}）",
        f"模型文件：{args.checkpoint}（第 {payload.get('step', '?')} 步）",
        "模型每步下面的一行：“把握”是它给所选动作的概率，“其次”是概率第二、第三的动作，"
        "“局面评估”是它对胜负的估计（+1 必胜，-1 必败）。它总是选概率最高的动作，和评估时一致。",
    ]
    prefix = Path(args.output)
    prefix.parent.mkdir(parents=True, exist_ok=True)
    replay_path = prefix.with_name(prefix.name + ".replay.json")
    notes_path = prefix.with_name(prefix.name + ".notes.json")
    replay_path.write_text(json.dumps(replay))
    notes_path.write_text(json.dumps({"header": header, "commands": notes}, ensure_ascii=False))
    print(f"{outcome}\nhearth-cli replay {replay_path} --notes {notes_path} --locale {args.locale}")


if __name__ == "__main__":
    main()
