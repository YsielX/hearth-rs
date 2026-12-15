"""Paired checks for the architecture ablation, with independent gate diagnostics."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from exit_architecture import FIRST, KINDS, LAST, OFFSETS, actors, extra_panel, pick
from exit_mixture import SEEDS, schedules
from exit_mixture_report import legacy, paired, panel, write_view
from exit_transfer import labels, model_path, persist, read, records, sha


def validate(a, meta):
    if (
        sha(a.run / "initial.pt") != meta["anchor"]
        or sha(a.out / "base.pt") != meta["anchor"]
        or sha(a.cache / "data.json") != meta["cache"]
        or sha(a.run / "evaluation_matches.json") != meta["schedule"]
        or any(sha(labels(a.run, int(i))) != v for i, v in meta["labels"].items())
    ):
        raise ValueError("changed input")
    hashes = {n: sha(model_path(a.run, a.out, n)) for n in actors()}
    ref = read(a.mix / "report.json")["models"]
    rows = records(a.cache, "train")
    for i, seed in enumerate(SEEDS):
        if hashes[f"shared{i}"] != ref[f"r{i}-p050"]:
            raise ValueError("changed shared control")
        keys = [[list(r["key"]) for r in b] for b in schedules(rows, seed)[50]]
        for kind in KINDS:
            folder = a.out / (kind + str(i))
            x = read(folder / "inputs.json")
            if (
                x["keys"] != keys
                or x["seed"] != seed
                or x["corrections"] != 1024
                or not x["anchored"]
                or not np.allclose(x["lr"], [2e-5, 2e-4, 3e-4], atol=0)
            ):
                raise ValueError("training panels differ")
            if kind == "shared":
                folder = a.mix / f"r{i}-p050"
            losses = list(
                map(json.loads, (folder / "loss.jsonl").read_text().splitlines())
            )
            if [l["step"] for l in losses] != list(range(1, 129)) or not all(
                math.isfinite(y) for l in losses for y in l.values()
            ):
                raise ValueError("unfinished updates")
    return hashes


def summarize(values, ids, unit=1):
    result = {}
    for k, x in values.items():
        result[k] = {
            "rate": float(x.mean()),
            "by_seed": (x.sum(axis=1) * unit).tolist(),
            "mean_points": float(x.sum(axis=1).mean() * unit),
            "initial": paired(x, values["initial"], ids),
            "shared": paired(x, values["shared"], ids),
        }
    return result


def turn_table(rows, forced=True):
    if not rows:
        raise ValueError("empty turn set")
    ids = [r["game_seed"] for r in rows]

    def wins(n):
        if any(len(r["scores"][n]) != 3 for r in rows):
            raise ValueError("wrong number of worlds")
        return [all(r["scores"][n]) for r in rows]

    kinds = (*KINDS, "normal", "special") if forced else KINDS
    if all("equal0" in row["scores"] for row in rows):
        kinds = (*kinds, "hard", "equal")
    data = {"initial": np.array([wins("initial")] * len(SEEDS))}
    for kind in kinds:
        data[kind] = np.array([wins(kind + str(i)) for i in range(len(SEEDS))])
    out = summarize(data, ids)
    for kind in kinds:
        v = data[kind]
        out[kind].update(
            gained=(v & ~data["initial"]).sum(axis=1).tolist(),
            lost=(~v & data["initial"]).sum(axis=1).tolist(),
            changed_first=[
                sum(r["first"][kind + str(i)] != r["first"]["initial"] for r in rows)
                for i in range(len(SEEDS))
            ],
        )
    result = {"n": len(rows), "scores": out}
    if forced:
        left, right = data["normal"], data["special"]
        gate = np.array(
            [[r["gate"][f"split{i}"] for r in rows] for i in range(len(SEEDS))]
        )

        def stats(mask):
            return {
                "cases": int(mask.sum()),
                "passed": int(data["split"][mask].sum()),
                "weight": float(gate[mask].mean()) if mask.any() else None,
            }

        result["gate"] = {
            "mean": float(gate.mean()),
            "union_count": (left | right).sum(axis=1).tolist(),
            "normal_only": stats(left & ~right),
            "special_only": stats(right & ~left),
            "both": stats(left & right),
            "neither": stats(~left & ~right),
        }
        if (left & ~right).any() and (right & ~left).any():
            delta = gate[right & ~left][:, None] - gate[left & ~right][None, :]
            result["gate"]["auc"] = float(
                (delta > 0).mean() + 0.5 * (delta == 0).mean()
            )
    return result


def turns(a, meta, hashes):
    dev = read(a.out / "selection.json")
    test = read(a.out / "turns.json")
    if (
        dev["models"] != hashes
        or test["models"] != hashes
        or dev["name"] != pick(dev["rows"])[0]
        or [r["key"] for r in dev["rows"]] != meta["dev"]
        or not all(151 <= r["key"][0] < FIRST for r in dev["rows"])
        or [r["key"] for r in test["rows"]] != meta["test"]
        or not all(FIRST <= r["key"][0] <= LAST for r in test["rows"])
    ):
        raise ValueError("inconsistent evaluation config")
    control = [r for r in read(a.mix / "turns.json")["rows"] if r["correction"]]
    for x, y in zip(dev["rows"], control, strict=True):
        if (
            x["key"] != y["key"]
            or x["scores"]["initial"] != y["scores"]["initial"]
            or any(
                x["scores"][f"shared{i}"] != y["scores"][f"r{i}-p050"]
                for i in range(len(SEEDS))
            )
        ):
            raise ValueError("failed to reproduce the old control")
    hard = [r for r in test["rows"] if r["correction"]]
    if [r["key"] for r in hard] != meta["hard"] or [
        r["key"] for r in test["fresh"]
    ] != meta["hard"]:
        raise ValueError("incomplete resampling")
    observed = read(a.out / "extra.json")
    expected = extra_panel(a.run)
    if (
        observed["models"] != hashes
        or observed["labels"] != expected["labels"]
        or [r["key"] for r in observed["rows"]] != expected["hard"]
        or [r["key"] for r in observed["fresh"]] != expected["hard"]
        or {r["game_seed"] for r in observed["rows"]}
        & {r["game_seed"] for r in test["rows"]}
    ):
        raise ValueError("changed supplementary panel")
    diagnostic = read(a.out / "router.json")
    if diagnostic["models"] != hashes:
        raise ValueError("wrong diagnostic models")
    for label, base in (("rows", hard), ("fresh", test["fresh"])):
        for old, new in zip(base + observed[label], diagnostic[label], strict=True):
            if (
                old["key"] != new["key"]
                or old.get("seeds") != new.get("seeds")
                or old["game_seed"] != new["game_seed"]
                or old["scores"].keys() & new["scores"].keys()
            ):
                raise ValueError("routing panels differ")
            for field in ("scores", "first"):
                old[field].update(new[field])
    return {
        "dev": turn_table(dev["rows"], False),
        "extra": turn_table(observed["rows"]),
        "pooled": turn_table(hard + observed["rows"]),
        "pooled_fresh": turn_table(test["fresh"] + observed["fresh"]),
        "all": turn_table(test["rows"]),
        "hard": turn_table(hard),
        "others": turn_table([r for r in test["rows"] if not r["correction"]]),
        "multiple_changes": turn_table([r for r in hard if r["changed_actions"] > 1]),
        "one_change": turn_table([r for r in hard if r["changed_actions"] == 1]),
        "fresh": turn_table(test["fresh"]),
    }


def games(a, hashes, seed):
    data = {}
    for kind in ("initial", *KINDS):
        results = []
        for i, offset in enumerate(OFFSETS):
            n = kind if kind == "initial" else kind + str(i)
            results.append(panel(a.out, n, hashes[n], seed, offset))
        data[kind] = np.array(results)
    summary = summarize(
        {k: v.reshape(len(SEEDS), -1) for k, v in data.items()}, list(range(144)), 4
    )
    for k, x in data.items():
        summary[k]["points_by_panel"] = (x.sum(axis=(0, 2)) * 4).tolist()
    return summary


def search(a, hashes, seed):
    result = legacy(SimpleNamespace(out=a.out, source=a.cache), hashes, seed)
    old = read(a.mix / "selection.json")["name"]
    new = read(a.out / "selection.json")["name"]
    if read(a.mix / "report.json")["models"][old] != hashes["shared0"]:
        raise ValueError("mismatched legacy panel")

    def gain(path, n, h):
        s, p = [
            panel(path, n, h, seed, 0, 36, look).reshape(1, -1)
            for look in (True, False)
        ]
        return s - p

    result["shared0"] = read(a.mix / "report.json")["lookahead"][old]
    result["change_vs_shared"] = paired(
        gain(a.out, new, hashes[new]),
        gain(a.mix, old, hashes["shared0"]),
        list(range(72)),
    )
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for n in ("out", "run", "mix", "cache"):
        p.add_argument("--" + n, type=Path, required=True)
    a = p.parse_args()
    meta = read(a.out / "data.json")
    hashes = validate(a, meta)
    seed = read(a.run / "manifest.json")["arguments"]["seed"] + 10**12
    report = {
        "models": hashes,
        "turns": turns(a, meta, hashes),
        "games": games(a, hashes, seed),
        "lookahead": search(a, hashes, seed),
    }
    persist(a.out / "report.json", report)
    write_view(a.out, report)
    print(a.out / "report.json")


if __name__ == "__main__":
    main()
