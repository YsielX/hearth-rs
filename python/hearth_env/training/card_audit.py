"""Record fixed-panel evaluation and audit actual held-out card opportunities."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import torch

from hearth_env import HearthEnv

from .adaptive import evaluate
from .rollout import ParallelCollector
from .trajectory import read_episodes


def summarize_cards(episodes, card_ids, *, expected_split="validation"):
    if expected_split not in {"validation", "test"}:
        raise ValueError("card audit only accepts validation or test episodes")
    cards = {card: {"games_in_deck": set(), "games_seen_in_hand": set(),
                    "playable_turns": set(), "turns_played": set(),
                    "attackable_turns": set(), "turns_attacked": set(),
                    "plays": 0, "attacks": 0, "cases": []} for card in card_ids}
    games = 0
    for game, episode in enumerate(episodes):
        if episode.get("split") != expected_split or len(episode.get("evaluation_seats", [])) != 1:
            raise ValueError("card audit requires explicitly marked single-student evaluation episodes")
        games += 1
        seat = episode["evaluation_seats"][0]
        for card in set(episode["match_config"]["decks"][seat]).intersection(cards):
            cards[card]["games_in_deck"].add(game)
        for index, step in enumerate(episode["steps"]):
            decision = step["decision"]
            if decision["actor_seat"] != seat:
                continue
            observation = decision["observation"]
            turn = (game, observation["turn"])
            entities = {e["entity"]: e for e in observation["entities"]}
            for entity in entities.values():
                card = entity.get("card_id")
                if card in cards and entity.get("controller") == "self_player" and entity.get("area") == "hand":
                    cards[card]["games_seen_in_hand"].add(game)
            chosen = step["action_index"]
            if not 0 <= chosen < len(decision["actions"]):
                raise ValueError("invalid recorded action in card audit")
            for action_index, action in enumerate(decision["actions"]):
                kind = action.get("kind")
                if kind not in {"play_card", "play_card_at", "attack"}:
                    continue
                for ref in set(action.get("sources", [])):
                    entity = entities.get(ref, {})
                    card = entity.get("card_id")
                    if card not in cards or entity.get("controller") != "self_player":
                        continue
                    bucket = cards[card]
                    play = kind != "attack"
                    bucket["playable_turns" if play else "attackable_turns"].add(turn)
                    if action_index == chosen:
                        bucket["turns_played" if play else "turns_attacked"].add(turn)
                        bucket["plays" if play else "attacks"] += 1
                        if len(bucket["cases"]) < 12:
                            bucket["cases"].append({"episode_index": game, "step_index": index,
                                                    "seed": episode["seed"], "student_seat": seat,
                                                    "turn": observation["turn"], "action": action,
                                                    "source_stats": entity})
    result = {}
    for card, bucket in cards.items():
        result[card] = {key: len(value) if isinstance(value, set) else value for key, value in bucket.items()}
        result[card]["play_turn_conversion"] = len(bucket["turns_played"]) / max(len(bucket["playable_turns"]), 1)
        result[card]["attack_turn_conversion"] = len(bucket["turns_attacked"]) / max(len(bucket["attackable_turns"]), 1)
    return {"games": games, "cards": result,
            "interpretation": "Opportunities count distinct game/turn pairs per card, not repeated legal actions or decision steps. Delay or non-use is not an error label. These measures describe use, not optimality."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--study-run", required=True)
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--panel", default="heldout_cards")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    torch.set_num_threads(2)
    root, checkpoint, output = Path(args.study_run).resolve(), Path(args.checkpoint).resolve(), Path(args.output_dir).resolve()
    manifest = json.loads((root / "manifest.json").read_text())
    panels = json.loads((root / "evaluation_matches.json").read_text())
    matches = panels[args.panel]
    seed = manifest["eval_seed"] + list(panels).index(args.panel) * 10**6
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError("use an empty audit directory to preserve evaluation evidence")
    identity = {"study_run": str(root), "checkpoint": str(checkpoint),
                "checkpoint_sha256": hashlib.sha256(checkpoint.read_bytes()).hexdigest(),
                "panel": args.panel, "seed": seed}
    (output / "manifest.json").write_text(json.dumps(identity, indent=2))
    env = HearthEnv(manifest["arguments"]["data"], matches[0], history_limit=96)
    collector = ParallelCollector(manifest["arguments"]["data"], env.match_config,
                                  workers=args.workers, history_limit=96,
                                  failure_dir=output / "failures")
    episodes = output / "episodes.jsonl.gz"
    try:
        evaluation = evaluate(collector, env, checkpoint, matches, seed, episode_path=episodes)
    finally:
        collector.close()
    result = {"identity": identity, "evaluation": evaluation,
              "card_usage": summarize_cards(read_episodes([episodes]), manifest["holdout_cards"])}
    (output / "result.json").write_text(json.dumps(result, indent=2))
    print(json.dumps({"score": evaluation["score"], "card_usage": result["card_usage"]}))


if __name__ == "__main__":
    main()
