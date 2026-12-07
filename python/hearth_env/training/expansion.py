"""Freeze shared new expert data and run matched continuation comparisons.

This module never calls a teacher. Label pools are collected separately under
the cumulative budget; ten percent of new parents are reserved before fitting.
"""
from __future__ import annotations

import argparse
from collections import Counter
from copy import deepcopy
import fcntl
import gzip
import hashlib
import json
from pathlib import Path
import shutil

import torch
from hearth_env import HearthEnv

from .adaptive import label_metrics
from .catalog import CardCatalog
from .checkpoint import load_checkpoint
from .config import TrainConfig
from .study_report import paired_difference
from .tensorize import Tensorizer
from .tuning import BASE, read_label_rows, read_labels, run_many, sha, validate_labels, write_json


def reserve_new_parents(rows):
    """Split by parent identity alone, independently of answers and model loss."""
    result, parents = [], set()
    for source in rows:
        row = deepcopy(source)
        sample = row["sample"]
        if sample["split"] != "train" or sample["parent_seed"] in parents:
            raise ValueError("expanded labels must have independent training parents")
        parents.add(sample["parent_seed"])
        digest = hashlib.sha256(f"expansion-validation-v1:{sample['parent_seed']}".encode()).digest()
        row["expert_origin"] = "expanded"
        row["original_split"] = sample["split"]
        sample["split"] = "validation" if int.from_bytes(digest[:8], "big") % 10 == 0 else "train"
        result.append(row)
    return result


def specifications():
    base = BASE | dict(ppo_epochs=1)
    specs = {}
    for name, source, coefficient, overrides in (
        ("ppo_e1", "legacy", 0., {}),
        ("old_bc01", "legacy", .1, {}),
        ("mixed_bc01", "all", .1, {}),
        ("mixed_bc03", "all", .3, {}),
        ("mixed_bc01_lr1e5", "all", .1, {"ppo_learning_rate": 1e-5}),
        ("mixed_bc01_e4", "all", .1, {"ppo_epochs": 4}),
    ):
        specs[name] = dict(config=TrainConfig(**(base | {"ppo_bc_coefficient": coefficient} | overrides)).to_dict(),
                           expert_source=source, extra_uses=60 if coefficient else 0,
                           target_kl=.03)
    return specs


def prepare(directory, source, pools):
    if directory.exists():
        raise ValueError("use a new directory for a new frozen expansion plan")
    source = source.resolve()
    plan = json.loads((source / "plan.json").read_text())
    for path, expected in ((source / "origin.pt", plan["origin_sha256"]),
                           (source / "labels.jsonl.gz", plan["labels_sha256"]),
                           (Path(plan["split_manifest"]), plan["split_manifest_sha256"])):
        if sha(path) != expected:
            raise ValueError(f"source input changed: {path}")
    old = read_label_rows(source)
    for row in old:
        row["expert_origin"] = "legacy"
    expanded, sources = [], []
    for pool in pools:
        pool = pool.resolve()
        manifest = json.loads((pool / "manifest.json").read_text())
        result = json.loads((pool / "label-result.json").read_text())
        if (not result["labels_exported"] or manifest["actor_sha256"] != plan["origin_sha256"]
                or manifest["tuning_plan_sha256"] != sha(source / "plan.json")
                or sha(pool / "candidates.jsonl.gz") != manifest["candidates_sha256"]
                or sha(pool / "labels.jsonl.gz") != result["labels_sha256"]):
            raise ValueError("expanded pool input or provenance changed")
        states = result["teacher"]["states"]
        if any(states.get(s, 0) for s in ("pending", "running", "budget_exhausted")):
            raise ValueError("finish the label pool before freezing its training snapshot")
        with gzip.open(pool / "labels.jsonl.gz", "rt") as stream:
            rows = [json.loads(line) for line in stream]
        if len(rows) != result["labelled_decisions"] or not rows:
            raise ValueError("missing expanded expert answers")
        expanded.extend(rows)
        sources.append(dict(path=str(pool), labels=len(rows), calls=result["teacher"]["calls"],
                            labels_sha256=sha(pool / "labels.jsonl.gz"),
                            candidates_sha256=sha(pool / "candidates.jsonl.gz")))
    # Validate before reservation so a holdout card cannot slip into training.
    validate_labels(old + expanded)
    if {r["sample"]["parent_seed"] for r in old} & {r["sample"]["parent_seed"] for r in expanded}:
        raise ValueError("expanded parents overlap legacy data")
    expanded = reserve_new_parents(expanded)
    rows = old + expanded
    validate_labels(rows)
    counts = Counter(r["expert_origin"] + "_" + r["sample"]["split"] for r in rows)
    if not counts["expanded_train"] or not counts["expanded_validation"]:
        raise ValueError("expanded pool needs both training and reserved validation parents")
    directory.mkdir(parents=True, exist_ok=False)
    shutil.copy2(source / "origin.pt", directory / "origin.pt")
    with gzip.open(directory / "labels.jsonl.gz", "wt") as output:
        for row in rows:
            output.write(json.dumps(row) + "\n")
    plan.update(version=2, parent_tuning_plan=str(source / "plan.json"),
                parent_tuning_plan_sha256=sha(source / "plan.json"), expanded_sources=sources,
                labels_sha256=sha(directory / "labels.jsonl.gz"), label_counts=dict(counts),
                configurations=specifications(), screen_iterations=4, confirm_iterations=16,
                selection="All six prespecified arms continue to 16 iterations, independent of screen scores.",
                teacher_calls=0, shared_new_teacher_calls=sum(s["calls"] for s in sources),
                implementation_sha256={name: sha(Path(__file__).with_name(name))
                                       for name in ("expansion.py", "tuning.py", "ppo.py", "expert_replay.py")},
                notes=["Development validation only; previous final test stays untouched.",
                       "One shared expert pool for all arms; no per-arm teacher calls.",
                       "New-parent validation uses a fixed hash rule, before fitting; legacy validation is separate.",
                       "Same origin weights, Adam moments, rollout seed and evaluation panels as prior tuning.",
                       "Replay lifetime restarts per experimental branch; legacy prior uses remain recorded in rows.",
                       "Old versus mixed BC uses the same coefficient and update schedule; check realized presentations.",
                       "All six arms are confirmed; intervals are exploratory, pointwise and conditional on one seed."])
    write_json(directory / "plan.json", plan)
    print(json.dumps(dict(directory=str(directory), labels=dict(counts), arms=len(plan["configurations"]))), flush=True)


def origin_label_metrics(directory):
    """Measure the frozen origin on the new labels without replaying old games."""
    plan = json.loads((directory / "plan.json").read_text())
    path = directory / "origin-labels.json"
    if path.exists():
        if json.loads(path.read_text())["plan_sha256"] != sha(directory / "plan.json"):
            raise ValueError("origin label assessment plan changed")
        return
    if sha(directory / "origin.pt") != plan["origin_sha256"] or sha(directory / "labels.jsonl.gz") != plan["labels_sha256"]:
        raise ValueError("origin label assessment input changed")
    torch.set_num_threads(1)
    env = HearthEnv("data", plan["panels"]["screen"]["train"][0], history_limit=96)
    catalog = CardCatalog.build(env.card_catalog, env.pack_hash)
    model, _ = load_checkpoint(directory / "origin.pt", catalog, strict_pack=True)
    tensorizer = Tensorizer(catalog, model.config)
    labels = read_labels(directory)
    samples = {k: sample for values in labels.values() for k, sample in values}
    groups = {}
    for row in read_label_rows(directory):
        group = row["expert_origin"] + "_" + row["sample"]["split"]
        groups.setdefault(group, []).append(samples[row["key"]])
    write_json(path, dict(plan_sha256=sha(directory / "plan.json"),
                         checkpoint_sha256=plan["origin_sha256"],
                         label_groups={g: label_metrics(model, tensorizer, rows) for g, rows in groups.items()}))


def report(directory):
    plan = json.loads((directory / "plan.json").read_text())
    source = Path(plan["parent_tuning_plan"]).parent
    origin = json.loads((source / "origin-evaluation.json").read_text())
    if (sha(source / "plan.json") != plan["parent_tuning_plan_sha256"]
            or origin["checkpoint_sha256"] != plan["origin_sha256"]):
        raise ValueError("origin assessment or parent plan changed")
    results = {name: json.loads((directory / name / f"confirm-{plan['confirm_iterations']:06d}.json").read_text())
               for name in plan["configurations"]}
    for name, result in results.items():
        if sha(result["checkpoint"]) != result["checkpoint_sha256"]:
            raise ValueError("assessment checkpoint changed")
        metrics = [json.loads(p.read_text()) for p in sorted((directory / name).glob("metrics-*.json"))]
        assert len(metrics) == plan["confirm_iterations"]
        for key in ("optimizer_samples", "unique_optimizer_samples"):
            assert result["totals"][key] == sum(m["metrics"][key] for m in metrics)
        if result["expert_extra"]:
            assert result["expert_extra"]["presentations"] == sum(m["metrics"]["auxiliary_bc_samples"] for m in metrics)
        result["comparisons"] = {}
        for label, panels in (("origin", origin["evaluations"]["confirm"]),
                              ("ppo_e1", results["ppo_e1"]["evaluations"]),
                              ("old_bc01", results["old_bc01"]["evaluations"])):
            result["comparisons"][label] = {s: paired_difference(e["pair_scores"], panels[s]["pair_scores"])
                                            for s, e in result["evaluations"].items()}
        for split, evaluation in result["evaluations"].items():
            assert evaluation["valid"] and evaluation["health"]["errors"] == 0
            assert evaluation["complete_pair_groups"] == len(plan["panels"]["confirm"][split])
    write_json(directory / "results.json", dict(plan_sha256=sha(directory / "plan.json"),
               label_counts=plan["label_counts"], results=results))
    lines = ["# 新专家数据对照", "", "同一起点、同一训练种子；每组 512 局训练，每个确认面板 288 局。",
             "区间为逐项配对 bootstrap，未做多重比较校正；分数为胜局加半数平局除以总局数。", "",
             "| 配置 | 训练牌组得分 | 验证牌组得分 | 相对旧标签 BC 的验证差值及 95% 区间 | 专家样本呈现 | 新标签训练 / 留出准确率 |",
             "|---|---:|---:|---|---:|---|" ]
    for name, r in results.items():
        diff = r["comparisons"]["old_bc01"]["validation"]
        g = r["label_groups"]
        fit = f"{g['expanded_train']['accuracy']:.1%} / {g['expanded_validation']['accuracy']:.1%}"
        lines.append(f"| {name} | {r['evaluations']['train']['score']:.2%} | {r['evaluations']['validation']['score']:.2%} | "
                     f"{diff['difference']*100:+.2f} pp [{diff['ci95'][0]*100:+.2f}, {diff['ci95'][1]*100:+.2f}] | "
                     f"{(r['expert_extra'] or {}).get('presentations', 0)} | {fit} |")
    (directory / "results.md").write_text("\n".join(lines) + "\n")
    print(json.dumps({n: r["evaluations"]["validation"]["score"] for n, r in results.items()}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "run", "report"))
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--source", type=Path, default=Path("runs/tuning-20260908"))
    parser.add_argument("--pool", type=Path, action="append", default=[])
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--parallel", type=int, default=3)
    args = parser.parse_args()
    directory = args.directory.resolve()
    if args.workers < 1 or args.parallel < 1:
        parser.error("workers and parallel must be positive")
    if args.command == "prepare":
        if not args.pool:
            parser.error("prepare needs at least one --pool")
        prepare(directory, args.source, args.pool)
    elif args.command == "run":
        with (directory / "expansion.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            plan = json.loads((directory / "plan.json").read_text())
            origin_label_metrics(directory)
            for stage in ("screen", "confirm"):
                iterations = plan[stage + "_iterations"]
                pending = []
                for name in plan["configurations"]:
                    result_path = directory / name / f"{stage}-{iterations:06d}.json"
                    if result_path.exists():
                        saved = json.loads(result_path.read_text())
                        if sha(saved["checkpoint"]) != saved["checkpoint_sha256"]:
                            raise ValueError("saved assessment checkpoint changed")
                    else:
                        pending.append(name)
                run_many(directory, pending, iterations, stage, args.parallel, args.workers)
            report(directory)
    else:
        report(directory)


if __name__ == "__main__":
    main()
