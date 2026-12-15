"""Verify the paired ExIt mixture trial, then summarize it without pooling repeated roots."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import numpy as np
from exit_matches import SEARCH
from exit_mixture import (
    BATCH,
    FIRST,
    OFFSETS,
    RATES,
    SEEDS,
    STEPS,
    choose,
    count,
    name,
    schedules,
)
from exit_transfer import labels, model_path, persist, read, records, sha

PANELS = ("seen", "unseen")


def paired(left, right, ids):
    """Rows are replicates. Resample source games or four-game blocks jointly across replicates."""
    a, b = np.asarray(left, dtype=float), np.asarray(right, dtype=float)
    if (
        a.ndim != 2
        or a.shape != b.shape
        or a.shape[1] != len(ids)
        or not a.size
        or not np.isfinite(a).all()
        or not np.isfinite(b).all()
    ):
        raise ValueError("invalid paired observations")
    _, idx = np.unique(ids, return_inverse=True)
    numbers = np.bincount(idx)
    diffs = np.bincount(idx, weights=(a - b).mean(axis=0))
    rng = np.random.default_rng(0)
    draw = rng.integers(len(diffs), size=(5000, len(diffs)))
    samples = diffs[draw].sum(axis=1) / numbers[draw].sum(axis=1)
    return {
        "clusters": len(diffs),
        "difference": float((a - b).mean()),
        "by_seed": (a - b).mean(axis=1).tolist(),
        "ci95": np.quantile(samples, [0.025, 0.975]).tolist(),
    }


def summarize(values, ids, unit=1):
    result = {}
    for n, raw in values.items():
        a = np.asarray(raw, dtype=float)
        result[str(n)] = {
            "by_seed": (a.sum(axis=1) * unit).tolist(),
            "rate": float(a.mean()),
            "mean_points": float(a.sum(axis=1).mean() * unit),
            "initial": paired(a, values["initial"], ids),
            "zero": paired(a, values[0], ids),
        }
    return result


def mixture_weights(batches):
    """Fraction of the policy loss coefficients, before cross entropy."""
    total = special = 0.0
    seen = set()
    for batch in batches:
        actions = sum(len(r["moves"]) for r in batch)
        for r in batch:
            weight = (1.0 if r["win"] else 0.6) * (1 if r["changed"] else 0.15)
            mass = weight * len(r["moves"]) / actions
            total += mass
            if r["win"] and r["changed"]:
                seen.add(r["key"])
                special += mass
    return {"unique_hard": len(seen), "weight_share": special / total}


def validate(args, meta):
    if (
        meta["schedule"] != sha(args.run / "evaluation_matches.json")
        or meta["source"] != sha(args.source / "data.json")
        or meta["anchor"] != sha(args.run / "initial.pt")
    ):
        raise ValueError("inputs changed")
    if any(sha(labels(args.run, int(i))) != h for i, h in meta["labels"].items()):
        raise ValueError("changed labels")
    hashes = {"initial": meta["anchor"]}
    exposures = {}
    rows = records(args.source, "train")
    for rep, seed in enumerate(SEEDS):
        plan = schedules(rows, seed)
        for pct, batches in plan.items():
            model = name(rep, pct)
            folder = args.out / model
            inputs = read(folder / "inputs.json")
            losses = list(
                map(json.loads, (folder / "loss.jsonl").read_text().splitlines())
            )
            expected = [[list(r["key"]) for r in batch] for batch in batches]
            if (
                inputs["keys"] != expected
                or inputs["seed"] != seed
                or not inputs["anchored"]
                or not np.allclose(inputs["lr"], [2e-5, 2e-4, 3e-4], atol=0)
                or inputs["corrections"] != count(pct)
                or inputs["routes"] != BATCH * STEPS
                or [r["step"] for r in losses] != list(range(1, STEPS + 1))
                or not all(math.isfinite(v) for r in losses for v in r.values())
            ):
                raise ValueError("invalid training run " + model)
            hashes[model] = sha(model_path(args.run, args.out, model))
            exposures[model] = mixture_weights(batches)
    return hashes, exposures


def turn_table(rows):
    if not rows:
        raise ValueError("empty turn panel")

    def solve(model):
        if any(len(r["scores"][model]) != 3 for r in rows):
            raise ValueError("incomplete turn")
        return [all(r["scores"][model]) for r in rows]

    values = {"initial": [solve("initial")] * len(SEEDS)}
    values.update(
        {p: [solve(name(rep, p)) for rep in range(len(SEEDS))] for p in RATES}
    )
    result = summarize(values, [row["game_seed"] for row in rows])
    for p in RATES:
        a, b = np.asarray(values[p]), np.asarray(values["initial"])
        result[str(p)]["gained"] = (a & ~b).sum(axis=1).tolist()
        result[str(p)]["lost"] = (~a & b).sum(axis=1).tolist()
    return {"n": len(rows), "scores": result}


def turns(out, meta, hashes):
    dev = read(out / "selection.json")
    test = read(out / "turns.json")
    if dev["models"] != hashes or test["models"] != hashes:
        raise ValueError("checkpoint mismatch")
    if (
        not all(101 <= r["key"][0] < FIRST and r["correction"] for r in dev["rows"])
        or choose(dev["rows"])["name"] != dev["name"]
        or [r["key"] for r in test["rows"]] != meta["tasks"]
    ):
        raise ValueError("changed selection or test data")
    hard = [r for r in test["rows"] if r["correction"]]
    if len(hard) != meta["hard"] or [r["key"] for r in hard] != [
        r["key"] for r in test["fresh"]
    ]:
        raise ValueError("incomplete resampling")
    return {
        "dev": turn_table(dev["rows"]),
        "hard": turn_table(hard),
        "one_change": turn_table([r for r in hard if r["changed_actions"] == 1]),
        "multiple_changes": turn_table([r for r in hard if r["changed_actions"] > 1]),
        "others": turn_table([r for r in test["rows"] if not r["correction"]]),
        "all": turn_table(test["rows"]),
        "fresh": turn_table(test["fresh"]),
    }


def panel(out, model, h, seed, offset, groups=72, search=False, start=0):
    tag = "look" if search else "plain"
    d = read(out / "games" / f"{model}-{tag}-{start}-{groups}-{offset}.json")
    if (
        d["sha"] != h
        or d["name"] != model
        or d["seed"] != seed + offset
        or d["search"] != (SEARCH if search else None)
        or d["opponent"] != "heuristic"
        or d["groups"] != groups
        or d["offset"] != start
    ):
        raise ValueError("incorrect game schedule")
    panels = []
    for k in PANELS:
        v = d["panels"][k]
        s = np.asarray(v["scores"])
        if (
            s.size != 4 * (groups - start)
            or not np.isin(s, [0, 0.5, 1]).all()
            or s.reshape(-1, 4).mean(axis=1).tolist() != v["pair_scores"]
        ):
            raise ValueError("incomplete games")
        panels.append(v["pair_scores"])
    return np.array(panels)


def matches(out, hashes, seed):
    values = {}
    for p in ("initial", *RATES):
        results = []
        for rep, offset in enumerate(OFFSETS):
            n = "initial" if p == "initial" else name(rep, p)
            results.append(panel(out, n, hashes[n], seed, offset))
        values[p] = np.array(results)
    summary = summarize(
        {p: v.reshape(len(SEEDS), -1) for p, v in values.items()}, list(range(144)), 4
    )
    for p, v in values.items():
        summary[str(p)]["points_by_panel"] = (4 * v.sum(axis=(0, 2))).tolist()
    return summary


def legacy(args, hashes, seed):
    winner = read(args.out / "selection.json")["name"]
    old = read(args.source / "search-initial/results.json")
    if old["lookahead"] != SEARCH or list(old["sha256"].values()) != [
        hashes["initial"]
    ]:
        raise ValueError("unexpected search control")
    orig = panel(args.source, "initial", hashes["initial"], seed, 0)[:, :36]
    first = np.array([old["panels"][p]["lookahead"]["pair_scores"] for p in PANELS])
    extra = panel(args.source, "initial", hashes["initial"], seed, 0, 36, True, 12)
    ctrl = np.concatenate((first, extra), axis=1)
    rows = {}
    for n in ("initial", winner):
        plain, search = (
            (orig, ctrl)
            if n == "initial"
            else (
                panel(args.out, n, hashes[n], seed, 0, 36),
                panel(args.out, n, hashes[n], seed, 0, 36, True),
            )
        )
        rows[n] = {
            "plain": float(plain.sum() * 4),
            "search": float(search.sum() * 4),
            **paired(search.reshape(1, -1), plain.reshape(1, -1), list(range(72))),
        }
    rows["gain_change"] = paired(
        (search - plain).reshape(1, -1), (ctrl - orig).reshape(1, -1), list(range(72))
    )
    return rows


def write_view(out, data):
    template = Path(__file__).with_name("exit_mixture_view.html").read_text()
    chart = {"turns": data["turns"], "games": data["games"]}
    inline = json.dumps(chart, allow_nan=False, separators=(",", ":")).replace(
        "<", "\\u003c"
    )
    (out / "comparison.html").write_text(template.replace("__REPORT_JSON__", inline))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for k in ("run", "source", "out"):
        p.add_argument("--" + k, type=Path, required=True)
    args = p.parse_args()
    meta = read(args.out / "data.json")
    hashes, exposures = validate(args, meta)
    seed = read(args.run / "manifest.json")["arguments"]["seed"] + 10**12
    data = {
        "models": hashes,
        "exposures": exposures,
        "turns": turns(args.out, meta, hashes),
        "games": matches(args.out, hashes, seed),
        "lookahead": legacy(args, hashes, seed),
    }
    dest = args.out / "report.json"
    persist(dest, data)
    write_view(args.out, data)
    print(dest)


if __name__ == "__main__":
    main()
