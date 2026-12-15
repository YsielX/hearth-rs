"""Summarise the frozen ExIt experiment with matched outcomes and uncertainty."""

import argparse
import json
import math
from collections import defaultdict
from pathlib import Path

import numpy as np
from exit_matches import SEARCH
from exit_transfer import (
    ARMS,
    PROBES,
    SPLITS,
    games,
    labels,
    model_path,
    persist,
    pools,
    read,
    records,
    schedule,
    select,
    sha,
)
from hearth_env.training.study_report import paired_difference

PANELS = ("seen", "unseen")
MODELS = ("initial", "production", *ARMS)


def paired_rows(left, right, ids):
    """Resample whole source games, preserving the number of decisions in each."""
    if not left:
        raise ValueError("empty panel")
    groups = defaultdict(lambda: [0, 0])
    for x, y, key in zip(left, right, ids, strict=True):
        groups[key][0] += int(x) - int(y)
        groups[key][1] += 1
    data = np.asarray(list(groups.values()))
    rng = np.random.default_rng(0)
    counts = data[rng.integers(len(data), size=(5000, len(data)))].sum(axis=1)
    return {
        "groups": len(data),
        "n": len(left),
        "matched": sum(left),
        "gained": sum(x and not y for x, y in zip(left, right)),
        "lost": sum(y and not x for x, y in zip(left, right)),
        "difference": (sum(left) - sum(right)) / len(left),
        "ci95": np.quantile(counts[:, 0] / counts[:, 1], [0.025, 0.975]).tolist(),
    }


def turns(rows, name):
    def solved(actor):
        return [all(r["scores"][actor]) for r in rows]

    if any(len(r["scores"][name]) != 3 for r in rows):
        raise ValueError("expected three branches per turn")
    return paired_rows(solved(name), solved("initial"), [r["game_seed"] for r in rows])


def decisions(out, name, hashes):
    result = {}
    items = {}
    for split in SPLITS:
        data = read(out / "scores" / f"{name}-{split}.json")
        if data["sha"] != hashes[name]:
            raise ValueError("scored checkpoint mismatch")
        result[split] = {k: data[k] for k in ("all", "direct")}
        items[split] = data["items"]
    old = read(out / "scores/initial-test.json")["items"]
    cur = items["test"]
    first = {}
    for item in cur:
        first.setdefault(tuple(item["id"][:3]), item)
    for key, rows in (
        ("first_disagreement", list(first.values())),
        ("other", [i for i in cur if not i["win"]]),
    ):
        result["test"][key] = {"count": sum(i["correct"] for i in rows), "n": len(rows)}
    for label, ref in [
        ("vs_initial", old),
        ("vs_fast", read(out / "scores/fast-test.json")["items"]),
    ]:
        if any(
            (a["id"], a["target"]) != (b["id"], b["target"])
            for a, b in zip(cur, ref, strict=True)
        ):
            raise ValueError("different action panels")
        result[label] = paired_rows(
            [a["correct"] for a in cur],
            [b["correct"] for b in ref],
            [tuple(a["id"][:2]) for a in cur],
        )
    return result


def validate_inputs(run, out):
    data = read(out / "data.json")
    if sha(run / "initial.pt") != data["anchor"]:
        raise ValueError("anchor changed")
    previous = set()
    counts = {}
    for split, (lo, hi) in SPLITS.items():
        seeds = []
        for i in range(lo, hi + 1):
            if sha(labels(run, i)) != data["labels"][str(i)]:
                raise ValueError("source labels changed")
            seeds += [g["seed"] for g in games(run, i) if "seed" in g]
        if previous.intersection(seeds):
            raise ValueError("overlap between splits")
        previous.update(seeds)
        counts[split] = len(seeds)
    common = read(out / "standard/inputs.json")
    sources = pools(records(out, "train"))
    for name, (_, anchored, pool, repeat) in (ARMS | PROBES).items():
        info = read(out / name / "inputs.json")
        wanted = [r["key"] for batch in schedule(sources[pool], repeat) for r in batch]
        losses = list(
            map(json.loads, (out / name / "loss.jsonl").read_text().splitlines())
        )
        keys = [tuple(k) for b in info["keys"] for k in b]
        if (
            len(losses) != 128
            or info["anchored"] != anchored
            or keys != wanted
            or len(keys) != 2048
            or any(not math.isfinite(v) for row in losses for v in row.values())
            or any(not 1 <= k[0] <= SPLITS["train"][1] for k in keys)
        ):
            raise ValueError(f"invalid or incomplete training run for {name}")
        if name in ("fast", "free") and info["keys"] != common["keys"]:
            raise ValueError("different training schedule")
        if (
            name in ("fast", "free", "broad")
            and info["batch_profile"] != common["batch_profile"]
        ):
            raise ValueError("different lengths or number of winning samples")
        if name == "broad" and len(set(keys)) != 2048:
            raise ValueError("unexpected repeated training case")
    return counts


def probe(out, hashes):
    data = read(out / "probe.json")
    if any(h != hashes[n] for n, h in data["models"].items()):
        raise ValueError("probe model mismatch")
    keys = {tuple(k) for b in read(out / "probe/inputs.json")["keys"] for k in b}
    trained = [r for r in data["rows"] if tuple(r["key"]) in keys]
    used = {r["game_seed"] for r in trained}
    rest = [r for r in data["rows"] if r["game_seed"] not in used]
    if len(used) != 32 or len(trained) != 32:
        raise ValueError("invalid memorization probe")
    return {
        k: turns(rows, "probe") for k, rows in [("repeated", trained), ("other", rest)]
    }


def recheck(out):
    rows = read(out / "recheck.json")["rows"]
    error = max(r["control_error"] for r in rows)
    if error > 1e-4:
        raise ValueError("could not reproduce original policy scores")
    result = {"max_control_error": error}
    for direct, kind in [(True, "direct"), (False, "other")]:
        cases = [r for r in rows if r["direct"] == direct]
        result[kind] = {
            "n": len(cases),
            "original": sum(r["original"]["accepted"] for r in cases),
            "fresh": sum(r["fresh"]["accepted"] for r in cases),
            "positive": sum(r["fresh"]["advantage"] > 0 for r in cases),
            "trios": sum(t["accepted"] for r in cases for t in r["trios"]),
            "won_all": sum(r["fresh"]["wins"] == 12 for r in cases),
            "mean_gain": {
                k: sum(r[k]["advantage"] for r in cases) / len(cases)
                for k in ("original", "fresh")
            },
        }
    return result


def game_report(run, out, hashes, winner):
    seed = read(run / "manifest.json")["arguments"]["seed"] + 10**12

    def load(name, tag, count, start=0, fixed=False):
        offset = 20000000 if fixed else 0
        suffix = "-fixed" if fixed else ""
        path = out / "games" / f"{name}-{tag}-{start}-{count}-{offset}{suffix}.json"
        d = read(path)
        if (
            d["sha"] != hashes[name]
            or d["seed"] != seed + offset
            or d["opponent"] != (hashes["initial"] if fixed else "heuristic")
            or d["search"] != (SEARCH if tag == "look" else None)
        ):
            raise ValueError(f"unexpected evaluation {path}")
        panels = [d["panels"][key]["pair_scores"] for key in PANELS]
        if any(len(v) != count - start for v in panels):
            raise ValueError("incomplete paired evaluation")
        return panels

    def formal(i):
        d = read(run / f"evaluation-{i:06d}.json")["evaluations"]
        if any(not d[p]["valid"] for p in PANELS):
            raise ValueError("invalid reference evaluation")
        return [d[p]["pair_scores"] for p in PANELS]

    def summary(rows, control):
        return {
            "points": [sum(r) * 4 for r in rows],
            **paired_difference(rows[0] + rows[1], control[0] + control[1]),
        }

    plain = {n: load(n, "plain", 72) for n in ("initial", *ARMS, *PROBES)}
    plain["production"] = formal(100)
    if plain["initial"] != formal(0):
        raise ValueError("baseline schedule did not reproduce official results")
    result = {"plain": {n: summary(v, plain["initial"]) for n, v in plain.items()}}
    result["wide_vs_probe"] = summary(plain["wide"], plain["probe"])
    ref = load(winner, "plain", 72, fixed=True)
    result["head_to_head"] = summary(ref, [[0.5] * 72] * 2)

    # The first 12 groups were also run with the repository's full evaluator.
    original = read(out / "search-initial/results.json")
    if (
        original["lookahead"] != SEARCH
        or list(original["sha256"].values()) != [hashes["initial"]]
        or original["opponent"] is not None
    ):
        raise ValueError("initial search settings mismatch")
    initial = load("initial", "look", 36, start=12)
    replicated = load("initial", "look", 4)
    for i, k in enumerate(PANELS):
        panel = original["panels"][k]
        if (
            panel["plain"]["pair_scores"] != plain["initial"][i][:12]
            or replicated[i] != panel["lookahead"]["pair_scores"][:4]
            or not panel["lookahead"]["valid"]
            or len(panel["lookahead"]["pair_scores"]) != 12
        ):
            raise ValueError("search schedule mismatch")
        initial[i][:0] = panel["lookahead"]["pair_scores"]
    differences = []
    for name, look in [("initial", initial), (winner, load(winner, "look", 36))]:
        control = [v[:36] for v in plain[name]]
        result[name] = {
            **summary(look, control),
            "plain": [sum(x) * 4 for x in control],
        }
        differences.append(
            [
                x - y
                for x, y in zip(look[0] + look[1], control[0] + control[1], strict=True)
            ]
        )
    result["change_in_gain"] = paired_difference(differences[1], differences[0])
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--run", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    run, out = args.run, args.out
    select(out)
    winner = read(out / "selection.json")["winner"]
    hashes = {n: sha(model_path(run, out, n)) for n in (*MODELS, *PROBES)}
    result = {
        "games_with_seed": validate_inputs(run, out),
        "winner": winner,
        "probe": probe(out, hashes),
        "recheck": recheck(out),
        "models": {},
    }
    test = read(out / "finish-test.json")
    for name in PROBES:
        extra = read(out / f"{name}-test.json")
        if extra["models"] != {k: hashes[k] for k in ("initial", name)}:
            raise ValueError(f"unexpected model for {name}")
        for a, b in zip(test["rows"], extra["rows"], strict=True):
            if (
                a["key"] != b["key"]
                or a["scores"]["initial"] != b["scores"]["initial"]
                or a["game_seed"] != b["game_seed"]
            ):
                raise ValueError("turn panels differ")
            a["scores"][name] = b["scores"][name]
    hard = [r for r in test["rows"] if r["correction"]]
    result["wide_vs_probe_hard"] = paired_rows(
        [all(r["scores"]["wide"]) for r in hard],
        [all(r["scores"]["probe"]) for r in hard],
        [r["game_seed"] for r in hard],
    )
    for name in MODELS:
        if test["models"][name] != hashes[name]:
            raise ValueError("test model mismatch")
        result["models"][name] = {
            "actions": decisions(out, name, hashes),
            "turns": turns(test["rows"], name),
            "corrected_turns": turns(hard, name),
        }
    for name in PROBES:
        result["models"][name] = {
            "turns": turns(test["rows"], name),
            "corrected_turns": turns(hard, name),
        }
    result["games"] = game_report(run, out, hashes, winner)
    persist(out / "report.json", result)
    print(out / "report.json")


if __name__ == "__main__":
    main()
