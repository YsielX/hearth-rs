"""Read-only comparison of matched, immutable study evaluations and labels."""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
from pathlib import Path

import torch

from hearth_env import HearthEnv

from .adaptive import label_metrics
from .catalog import CardCatalog
from .checkpoint import load_checkpoint
from .tensorize import Tensorizer
from .trajectory import TrainingSample


def paired_difference(treatment, control, *, resamples=5000):
    if not treatment or len(treatment) != len(control):
        raise ValueError("paired comparison requires identical nonempty group counts")
    differences = [a - b for a, b in zip(treatment, control, strict=True)]
    rng = random.Random(0)
    means = sorted(
        sum(rng.choices(differences, k=len(differences))) / len(differences)
        for _ in range(resamples)
    )
    return {
        "pairs": len(differences),
        "difference": sum(differences) / len(differences),
        "ci95": [means[int(resamples * 0.025)], means[int(resamples * 0.975)]],
    }


def comparison(treatment, control):
    treatment, control = Path(treatment), Path(control)
    for file in ("evaluation_matches.json",):
        if json.loads((treatment / file).read_text()) != json.loads(
            (control / file).read_text()
        ):
            raise ValueError("evaluation panels differ")
    one = json.loads((treatment / "manifest.json").read_text())
    two = json.loads((control / "manifest.json").read_text())
    for key in ("pack_hash", "eval_seed", "holdout_cards"):
        if one[key] != two[key]:
            raise ValueError(f"study identity differs: {key}")
    for key in ("seed", "episodes", "batch_size"):
        if one["arguments"][key] != two["arguments"][key]:
            raise ValueError(f"training schedules differ: {key}")
    shared = sorted(
        {p.name for p in treatment.glob("evaluation-*.json")}
        & {p.name for p in control.glob("evaluation-*.json")}
    )
    points = []
    for name in shared:
        # Writers may still be writing the newest JSON; older points remain usable.
        try:
            a = json.loads((treatment / name).read_text())
            b = json.loads((control / name).read_text())
        except json.JSONDecodeError:
            continue
        engines = [
            record.get("engine_build", manifest.get("original_engine_build", manifest["engine_build"]))
            for record, manifest in ((a, one), (b, two))
        ]
        if engines[0] != engines[1]:
            raise ValueError(f"evaluation engines differ at {name}: {engines}")
        point = {
            "iteration": a["iteration"],
            "engine_build": engines[0],
            "games_per_arm": a["iteration"] * one["arguments"]["episodes"],
            "teacher_calls": a["teacher"]["calls"],
            "panels": {},
        }
        for panel in a["evaluations"]:
            x, y = a["evaluations"][panel], b["evaluations"][panel]
            if not x["valid"] or not y["valid"]:
                point["panels"][panel] = {"valid": False}
                continue
            point["panels"][panel] = {
                "teacher_score": x["score"],
                "control_score": y["score"],
                "teacher_by_class": {k: v["score"] for k, v in x["by_class"].items()},
                "control_by_class": {k: v["score"] for k, v in y["by_class"].items()},
                **paired_difference(x["pair_scores"], y["pair_scores"]),
            }
        points.append(point)
    return {
        "treatment": str(treatment),
        "control": str(control),
        "initialization": {
            "treatment": one.get("initialization"),
            "control": two.get("initialization"),
        },
        "pretraining_cost_in_games_per_arm": False,
        "engine_migrations": {
            "treatment": one.get("engine_migrations", []),
            "control": two.get("engine_migrations", []),
        },
        "points": points,
        "interpretation": "intervals are conditional on this training seed; repeated checkpoints are exploratory"
        + (
            "; training spans an explicit engine repair; compare recorded evaluation engines and inspect migration iterations"
            if one.get("engine_migrations") or two.get("engine_migrations")
            else ""
        )
        + (
            "; initialization differs: games_per_arm counts this study's PPO collection only, excluding source data collection and expert pretraining"
            if one.get("initialization") != two.get("initialization")
            else ""
        ),
    }


def expert_diagnostics(directory):
    directory = Path(directory)
    manifest = json.loads((directory / "manifest.json").read_text())
    match = json.loads((directory / "evaluation_matches.json").read_text())["seen"][0]
    env = HearthEnv(manifest["arguments"]["data"], match, history_limit=96)
    catalog = CardCatalog.build(env.card_catalog, env.pack_hash)
    model, payload = load_checkpoint(directory / "latest.pt", catalog, strict_pack=True)
    tensorizer = Tensorizer(catalog, model.config)
    samples = {"train": [], "validation": []}
    labels_by_class = {}
    uses = payload["expert_replay"]["uses"]
    for path in (directory / "teacher").glob("*/requests.sqlite3"):
        db = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)
        try:
            rows = db.execute(
                "SELECT key,sample,answer FROM requests WHERE status='validated'"
            ).fetchall()
        finally:
            db.close()
        for key, raw, answer in rows:
            item, label = json.loads(raw), json.loads(answer)["label"]
            split = item["split"]
            if split == "train" and not uses.get(key, 0):
                continue
            card_class = item["decision"]["observation"]["self_player"]["class"]
            group = labels_by_class.setdefault(split, {})
            group[card_class] = group.get(card_class, 0) + 1
            samples[split].append(
                TrainingSample(
                    item["decision"],
                    item["self_deck"],
                    label["action_index"],
                    0,
                    acceptable_actions=tuple(label["acceptable_actions"]),
                )
            )
    initial, _ = load_checkpoint(directory / "initial.pt", catalog, strict_pack=True)
    return {
        "iteration": payload["iteration"],
        "labels_by_class": labels_by_class,
        "label_metrics": {
            split: label_metrics(model, tensorizer, rows)
            for split, rows in samples.items()
        },
        "initial_validation_labels": label_metrics(
            initial, tensorizer, samples["validation"]
        ),
        "presentations": sum(uses.values()),
        "max_label_uses": max(uses.values(), default=0),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--treatment", required=True)
    parser.add_argument("--control", required=True)
    parser.add_argument("--output")
    parser.add_argument("--labels", action="store_true")
    args = parser.parse_args()
    torch.set_num_threads(2)
    result = comparison(args.treatment, args.control)
    if args.labels:
        result["expert_diagnostics"] = expert_diagnostics(args.treatment)
    text = json.dumps(result, indent=2)
    if args.output:
        Path(args.output).write_text(text)
    print(text)


if __name__ == "__main__":
    main()
