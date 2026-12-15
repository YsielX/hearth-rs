"""Re-evaluate production snapshots on a common panel of later public positions."""

import argparse
import json
import multiprocessing as mp
import random
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import benchmark_combo_decisions as bench
import exit_transfer as et
import numpy as np
import torch
from exit_heads import load_actor
from exit_matches import SEARCH
from exit_mixture_report import paired
from hearth_env.training.lookahead import LookaheadPolicy
from hearth_env.training.policies import ModelPolicy

STEPS = [0, 50, 100, 150, 200, 225]
PANELS = ("seen", "unseen")


def snapshot(run, i):
    return run / "snapshots" / f"step-{i:06d}.pt"


def setup(run, out):
    et.init(run, out)
    et.POLICIES = {
        str(i): LookaheadPolicy(
            ModelPolicy(load_actor(snapshot(run, i), et.CAT), et.TENSOR, device="cpu")
        )
        for i in STEPS
    }


def assess(key):
    i, j, k = key
    seeds = random.Random(20261214300000 + i * 1000 + j * 10 + k).sample(
        range(2**60, 2**61), 3
    )
    row = et.test_turn(key, branch_seeds=seeds)
    row["worlds"] = seeds
    return row


def turns(args):
    keys = []
    seen = set()
    hashes = {str(i): et.sha(snapshot(args.run, i)) for i in STEPS}
    for i in range(1, 251):
        for j, g in enumerate(et.games(args.run, i)):
            if "seed" not in g:
                continue
            if g["seed"] in seen:
                raise ValueError("repeated game")
            seen.add(g["seed"])
            if i > max(STEPS) and g["mode"] != "reserve":
                keys.extend(
                    (i, j, k) for k, r in enumerate(g["roots"]) if r["immediate"]
                )
    print("natural wins", len(keys), flush=True)
    with ProcessPoolExecutor(
        args.workers,
        mp_context=mp.get_context("fork"),
        initializer=setup,
        initargs=(args.run, args.out),
    ) as pool:
        rows = []
        for r in pool.map(assess, keys):
            rows.append(r)
            if len(rows) % 50 == 0:
                print("completed", len(rows), flush=True)
    if hashes != {str(i): et.sha(snapshot(args.run, i)) for i in STEPS}:
        raise ValueError("checkpoint changed")
    et.persist(args.out / "turns.json", {"models": hashes, "rows": rows})


def contrast(x, y, ids=None):
    if ids is None:
        ids = range(len(x))
    return paired([x], [y], ids)


@torch.no_grad()
def margins(args):
    """Look for progress hidden below the threshold for changing the greedy move."""
    et.init(args.run, args.out)
    data = et.read(args.out / "cross.json")
    public = {}
    for g in data["groups"]:
        for pos in g["rows"]:
            if pos["label"] not in ("keep", "freeze"):
                continue
            d = et.replay(et.ENV, g["match"], g["seed"], pos["prefix"])
            public[g["seed"], pos["label"]] = (d, g["match"]["decks"][0])
    results = {}
    for row in data["results"]:
        i = row["iteration"]
        path = snapshot(args.run, i)
        if et.sha(path) != row["sha256"]:
            raise ValueError("different checkpoint")
        actor = LookaheadPolicy(
            ModelPolicy(load_actor(path, et.CAT), et.TENSOR, device="cpu")
        )
        rec = {}
        for label in ("keep", "freeze"):
            probs, gaps, keep = [], [], []
            for r in row["records"]:
                if r["label"] != label:
                    continue
                d, deck = public[r["seed"], label]
                choices = bench.actions(d)
                logits = actor._forward([(d, deck)])[0][0]
                if int(logits.argmax()) != choices[r["choice"]]:
                    raise ValueError("action did not reproduce")
                policy = logits.softmax(0)
                probs.append(float(policy[choices[label]]))
                keep.append(float(policy[choices["keep"]]))
                gaps.append(
                    float(
                        logits[choices[label]]
                        - max(logits[v] for k, v in choices.items() if k != label)
                    )
                )
            rec[label] = {
                "probabilities": probs,
                "keep_probabilities": keep,
                "margins": gaps,
                "mean_probability": float(np.mean(probs)),
                "mean_margin": float(np.mean(gaps)),
            }
        results[i] = rec
        print(
            i,
            *(
                f"{rec[k]['mean_probability']:.5f} {rec[k]['mean_margin']:.3f}"
                for k in rec
            ),
            flush=True,
        )
    et.persist(args.out / "margins.json", results)


def control(run, i, groups=72):
    a = et.read(run / f"evaluation-{i:06d}.json")["evaluations"]
    if any(not a[k]["valid"] or len(a[k]["pair_scores"]) != 72 for k in PANELS):
        raise ValueError("invalid panel")
    return np.concatenate([a[k]["pair_scores"][:groups] for k in PANELS])


def search(args):
    run, out, ref = args.run, args.out, args.ref
    start = et.read(ref / "search-initial/results.json")
    rest = et.read(ref / "games/initial-look-12-36-0.json")
    end = et.read(out / "games/step225-look-0-36-0.json")
    anchor = et.sha(run / "initial.pt")
    seed = et.read(run / "manifest.json")["arguments"]["seed"] + 10**12
    if (
        start["lookahead"] != SEARCH
        or start["opponent"]
        or list(start["sha256"].values()) != [anchor]
    ):
        raise ValueError("initial protocol")
    for data, digest, offset in [
        (rest, anchor, 12),
        (end, et.sha(snapshot(run, 225)), 0),
    ]:
        if (
            data["sha"] != digest
            or data["seed"] != seed
            or data["search"] != SEARCH
            or data["opponent"] != "heuristic"
            or data["offset"] != offset
            or data["groups"] != 36
        ):
            raise ValueError("mismatched search conditions")
    if not np.array_equal(
        control(run, 0, 12),
        np.concatenate([start["panels"][k]["plain"]["pair_scores"] for k in PANELS]),
    ):
        raise ValueError("mismatched deals")
    before = np.concatenate(
        [
            start["panels"][k]["lookahead"]["pair_scores"]
            + rest["panels"][k]["pair_scores"]
            for k in PANELS
        ]
    )
    after = np.concatenate([end["panels"][k]["pair_scores"] for k in PANELS])
    a, b = control(run, 0, 36), control(run, 225, 36)
    return {
        "points": [sum(v) * 4 for v in [a, before, b, after]],
        "initial": contrast(before, a),
        "step225": contrast(after, b),
        "change": contrast(after - b, before - a),
        "plain": contrast(b, a),
        "look": contrast(after, before),
        "groups_for_one_point_half_width": int(
            np.ceil((1.96 * (after - b).std(ddof=1) / 0.01) ** 2)
        ),
    }


def history(root):
    """Within-run comparisons only. The three runs have different training settings."""
    results = {}
    for name in ("pool-20261210", "selfplay-20261211", "combo-20261212"):
        folder = root / ("study-v5-" + name)
        times = {}
        with (folder / "metrics.jsonl").open() as f:
            for line in f:
                row = json.loads(line)
                if row["event"] in ("baseline", "evaluation", "final"):
                    times[row["iteration"]] = row["time"]
        hours = {i: (t - times[0]) / 3600 for i, t in times.items()}
        early = min(times, key=lambda i: abs(hours[i] - 3))
        last = max(times)
        a, b = control(folder, early), control(folder, last)
        results[name] = {
            "rounds": [early, last],
            "hours": [hours[early], hours[last]],
            "points": [float(4 * a.sum()), float(4 * b.sum())],
            "change": contrast(b, a),
            "combo": [
                et.read(folder / f"evaluation-{i:06d}.json").get("combo_eval")
                for i in (early, last)
            ],
        }
    return results


def report(args):
    raw = et.read(args.out / "turns.json")
    rows = raw["rows"]
    if raw["models"] != {str(i): et.sha(snapshot(args.run, i)) for i in STEPS}:
        raise ValueError("changed snapshots")
    cross = {r["iteration"]: r for r in et.read(args.out / "cross.json")["results"]}
    teachers = {
        r["iteration"]: r for r in et.read(args.out / "teacher.json")["results"]
    }
    signal = et.read(args.out / "margins.json")
    data = {}
    for i in range(0, 226, 25):
        points = control(args.run, i)
        if cross[i]["sha256"] != et.sha(snapshot(args.run, i)):
            raise ValueError("cross-turn snapshot changed")
        if i in teachers and teachers[i]["sha256"] != cross[i]["sha256"]:
            raise ValueError("teacher snapshot changed")
        rec = {
            "points": sum(points) * 4,
            "vs_initial": contrast(points, control(args.run, 0)),
            "totals": et.read(args.run / f"metrics/{i:06d}.json")["totals"]
            if i
            else {},
            "cross": cross[i]["stats"],
            "preference": signal[str(i)],
            "teacher": teachers[i]["stats"] if i in teachers else None,
            "direct": et.read(args.run / f"evaluation-{i:06d}.json")["combo"]["solved"],
        }
        if i in STEPS:
            for name, test in [
                ("all", rows),
                ("corrected", [r for r in rows if r["correction"]]),
            ]:
                first = np.array([all(r["scores"]["0"]) for r in test])
                now = np.array([all(r["scores"][str(i)]) for r in test])
                mid = np.array([all(r["scores"]["100"]) for r in test])
                rec[name] = {
                    "n": len(test),
                    "wins": int(now.sum()),
                    "added": int((now & ~first).sum()),
                    "lost": int((~now & first).sum()),
                    "vs_initial": contrast(now, first, [r["game_seed"] for r in test]),
                    "vs_100": contrast(now, mid, [r["game_seed"] for r in test]),
                }
        data[i] = rec
        print(
            i,
            rec["points"],
            rec.get("all", {}).get("wins"),
            rec.get("corrected", {}).get("wins"),
            rec["cross"]["keep"]["first"],
            rec["cross"]["freeze"]["first"],
        )
    gains = search(args)
    print(gains)
    result = {"progress": data, "search": gains, "previous": history(args.run.parent)}
    et.persist(args.out / "progress.json", result)
    view = Path(__file__).with_name("exit_progress_view.html").read_text()
    (args.out / "progress.html").write_text(
        view.replace(
            "__DATA__", json.dumps(result, allow_nan=False).replace("<", "\\u003c")
        )
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    tasks = {"turns": turns, "margins": margins, "report": report}
    p.add_argument("task", choices=list(tasks))
    for opt in ("run", "out", "ref"):
        p.add_argument("--" + opt, type=Path, required=True)
    p.add_argument("--workers", type=int, default=8)
    opts = p.parse_args()
    tasks[opts.task](opts)
