"""Train and evaluate a selector using paired terminal score differences."""

import argparse
import multiprocessing as mp
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import exit_router as er
import exit_transfer as et
import numpy as np
import torch
from exit_mixture_report import paired
from hearth_env.training.distribution import policy_logits
from hearth_env.training.evaluate import paired_configurations
from hearth_env.training.tensorize import collate

FEATURES = ("confidence", "state", "all")
PENALTIES = (0.001, 0.01, 0.1)
SIZES = (10, 25, 50, 100)
OFFSET = 90_000_000
POLICIES = ("normal", "special", "old", "soft", "learned")


def dataset(args, split):
    lo, hi = er.SPLITS[split]
    hashes, rows = {}, []
    actor = et.sha(er.actor_path(args))
    expected = set()
    for i in range(lo, hi + 1):
        label = et.sha(et.labels(args.run, i))
        for j, g in enumerate(et.games(args.run, i)):
            if g["mode"] != "reserve":
                expected.update((i, j, k, g["seed"]) for k, _ in enumerate(g["roots"]))
        for part in range(3):
            path = er.shard_path(args.out, i, part)
            payload = torch.load(path, weights_only=True)
            if payload["meta"] != {
                "version": er.VERSION,
                "i": i,
                "part": part,
                "source": label,
                "actor": actor,
            }:
                raise ValueError("inconsistent inputs")
            hashes[path.name] = et.sha(path)
            rows.extend(payload["rows"])
    if (
        len(rows) != len(expected)
        or {(*r["key"], r["game_seed"]) for r in rows} != expected
    ):
        raise ValueError("incomplete sample")
    counts = dict(Counter(r["status"] for r in rows))
    valid = [r for r in rows if r["status"] == "paired"]
    for r in valid:
        if r["seeds"] != er.worlds(*r["key"]) or len(r["scores"]) != 2 * len(
            r["seeds"]
        ):
            raise ValueError("unpaired sample")
    x = np.stack([r["features"].numpy() for r in valid]).astype(np.float64)
    scores = np.asarray([r["scores"] for r in valid]).reshape(len(valid), -1, 2)
    ids = np.array([r["game_seed"] for r in valid], dtype=np.int64)
    delta = (scores[:, :, 1] - scores[:, :, 0]).mean(axis=1)
    meta = {
        "actor": actor,
        "hashes": hashes,
        "counts": counts,
        "paired_games": len(set(ids)),
        "steps": sum(r["steps"] for r in valid),
        "worlds": scores.shape[1],
        "normal": int((delta < 0).sum()),
        "special": int((delta > 0).sum()),
        "tied": int((delta == 0).sum()),
    }
    if not np.isfinite(x).all() or not np.isin(scores, [0.0, 0.5, 1.0]).all():
        raise ValueError("bad paired data")
    return {
        "x": x,
        "scores": scores,
        "ids": ids,
        "y": delta,
        "meta": meta,
        "rounds": np.array([r["key"][0] for r in valid]),
        "seeds": {r["game_seed"] for r in rows},
        "world_ids": {s for r in valid for s in r["seeds"]},
    }


def fit(x, y, kind, penalty):
    """Ridge on a centered public vector, with a free intercept and scaled L2."""
    n, p = x.shape
    cols = {"confidence": slice(0, 10), "state": slice(10, 266), "all": slice(None)}[
        kind
    ]
    z = x[:, cols]
    scale = np.maximum(z.std(axis=0), 1e-4)
    z = (z - z.mean(axis=0)) / scale
    reg = penalty * n * z.shape[1]
    target = y - y.mean()
    if z.shape[1] <= n:
        coef = np.linalg.solve(z.T @ z + reg * np.eye(z.shape[1]), z.T @ target)
    else:
        coef = z.T @ np.linalg.solve(z @ z.T + reg * np.eye(n), target)
    w = np.zeros(p)
    w[cols] = coef / scale
    return {
        "kind": kind,
        "penalty": penalty,
        "w": w.tolist(),
        "bias": float(y.mean() - x.mean(axis=0) @ w),
    }


def predict(model, x):
    return x @ np.asarray(model["w"]) + model["bias"]


def decision(model, x):
    return predict(model, x) > 0


def validate_splits(panels):
    used, worlds = set(), set()
    for data in panels:
        if used & data["seeds"] or worlds & data["world_ids"]:
            raise ValueError("train/test overlap")
        used.update(data["seeds"])
        worlds.update(data["world_ids"])


def train(args):
    tr, dev = [dataset(args, key) for key in ("train", "dev")]
    validate_splits([tr, dev])
    grid = []
    for kind in FEATURES:
        for penalty in PENALTIES:
            model = fit(tr["x"], tr["y"], kind, penalty)
            choose = decision(model, dev["x"])
            grid.append(
                {
                    "kind": kind,
                    "penalty": penalty,
                    "gain": float((choose * dev["y"]).mean()),
                    "special": int(choose.sum()),
                }
            )
    winner = max(grid, key=lambda t: t["gain"])
    curve = {}
    for n in SIZES:
        take = tr["rounds"] < er.SPLITS["train"][0] + n
        curve[str(n)] = {
            "n": int(take.sum()),
            "nonzero": int(np.count_nonzero(tr["y"][take])),
            "model": fit(
                tr["x"][take], tr["y"][take], winner["kind"], winner["penalty"]
            ),
        }
    result = {
        "train": tr["meta"],
        "dev": dev["meta"],
        "grid": grid,
        "selection": winner,
        "fixed": "special" if dev["y"].mean() > 0 else "normal",
        "curve": curve,
    }
    et.persist(args.out / "selector.json", result)
    print("dev", grid, "chosen", winner, flush=True)


def selected(data):
    return data["curve"][str(SIZES[-1])]["model"]


def compare(left, right, ids):
    return paired([left], [right], ids)


def score(data, model):
    first = data["scores"].mean(axis=1)
    x, y, ids = (data[k] for k in ("x", "y", "ids"))
    choices = {
        "normal": np.zeros(len(x), dtype=bool),
        "special": np.ones(len(x), dtype=bool),
        "old": x[:, 0] >= 0.5,
        "learned": decision(selected(model), x),
    }
    choices.update({n: decision(v["model"], x) for n, v in model["curve"].items()})
    result = {}
    for name, select in choices.items():
        picked = np.where(select, first[:, 1], first[:, 0])
        result[name] = {
            "special": int(select.sum()),
            "points": float(picked.sum()),
            "score": float(picked.mean()),
            "correct": int(((y > 0) & select | (y < 0) & ~select).sum()),
            "special_wins": int(((y > 0) & select).sum()),
            "normal_wins": int(((y < 0) & ~select).sum()),
            "vs_normal": compare(picked, first[:, 0], ids),
            "vs_special": compare(picked, first[:, 1], ids),
            "vs_old": compare(
                picked, np.where(choices["old"], first[:, 1], first[:, 0]), ids
            ),
        }
    return result


def stability(test, default):
    """Estimate replicability using disjoint pairs of hidden worlds within each root."""
    s = test["scores"]
    if s.shape[1] != 4:
        raise ValueError("expected 4 test worlds")
    diff = s[:, :, 1] - s[:, :, 0]
    left, right = diff[:, :2].mean(axis=1), diff[:, 2:].mean(axis=1)

    def route(a):
        return np.where(a == 0, default == "special", a > 0)

    cross = (route(left) * right + route(right) * left) / 2
    return {
        "both_nonzero": int(np.count_nonzero(left * right)),
        "same_sign": int((left * right > 0).sum()),
        "one_nonzero": int(((left == 0) ^ (right == 0)).sum()),
        "sample_best_vs_normal": float(np.maximum(test["y"], 0).mean()),
        "opposite_half_vs_normal": compare(cross, np.zeros(len(left)), test["ids"]),
    }


def data_curve(train, test, winner):
    """Assess sensitivity to which training rounds were sampled at each size."""
    rng = np.random.default_rng(31)
    values = {str(n): [] for n in SIZES}
    for rep in range(12):
        order = rng.permutation(np.unique(train["rounds"]))
        for n in SIZES:
            if rep and n == len(order):
                continue
            take = np.isin(train["rounds"], order[:n])
            model = fit(
                train["x"][take], train["y"][take], winner["kind"], winner["penalty"]
            )
            gain = (decision(model, test["x"]) * test["y"]).mean()
            values[str(n)].append(float(gain))
    return values


def report(args):
    saved = et.read(args.out / "selector.json")
    tr, dev, test = [dataset(args, k) for k in er.SPLITS]
    validate_splits([tr, dev, test])
    if saved["train"] != tr["meta"] or saved["dev"] != dev["meta"]:
        raise ValueError("changed training samples")
    results = {
        "test": test["meta"],
        "training": score(tr, saved),
        "validation": score(dev, saved),
        "evaluation": score(test, saved),
        "stability": stability(test, saved["fixed"]),
        "subsample_vs_normal": data_curve(tr, test, saved["selection"]),
    }
    file = args.out / "games.json"
    if file.exists():
        raw = et.read(file)
        if raw["meta"] != protocol(args):
            raise ValueError("mismatched game schedule or selector")
        values = np.asarray([r["scores"] for r in raw["rows"]])
        if (
            values.shape != (576, len(POLICIES))
            or not np.isin(values, [0, 0.5, 1]).all()
        ):
            raise ValueError("incomplete evaluation")
        metrics = {}
        for arm, v in zip(POLICIES, values.T, strict=True):
            metrics[arm] = {
                "points": float(v.sum()),
                "seen": float(v[:288].sum()),
                "unseen": float(v[288:].sum()),
                "vs_learned": compare(v, values[:, -1], np.arange(len(v)) // 4),
            }
        results["games"] = metrics
    et.persist(args.out / "report.json", results)
    print(results["test"]["counts"], results["stability"], flush=True)
    print(results["evaluation"]["learned"], flush=True)


def protocol(args):
    return {
        "actor": et.sha(er.actor_path(args)),
        "selector": et.sha(args.out / "selector.json"),
        "panels": et.sha(args.run / "evaluation_matches.json"),
        "seed": et.read(args.run / "manifest.json")["arguments"]["seed"]
        + 10**12
        + OFFSET,
        "policies": list(POLICIES),
    }


def setup_games(args):
    global ROUTER
    er.setup(args)
    data = et.read(args.out / "selector.json")
    if data["train"]["actor"] != et.sha(er.actor_path(args)):
        raise ValueError("different actor")
    ROUTER = selected(data)


def candidates(d, config):
    if d["observation"]["phase"] == "mulligan":
        deck = config["decks"][d["actor_seat"]]
        b = collate([et.TENSOR.encode(d, deck)])
        v = int(policy_logits(er.MODEL.policy_value(b)[0], b).argmax(-1).item())
        return [v, v], v, False, False
    logits, state, action = er.evaluate([d], config)
    pair = logits[0]
    moves = pair.argmax(-1).tolist()
    if moves[0] == moves[1]:
        return moves, moves[0], False, False
    x = er.describe(pair, state[0], action[0]).numpy()
    soft = int(torch.lerp(pair[0], pair[1], float(x[0])).argmax())
    return moves, soft, bool(x[0] >= 0.5), bool(decision(ROUTER, x))


def route(arm, turn, locked, entry):
    moves, soft, old, learned = entry
    if arm == "soft":
        return soft, None
    if arm in ("normal", "special"):
        return moves[int(arm == "special")], None
    if arm not in ("old", "learned"):
        raise ValueError(arm)
    if locked is None or locked[0] != turn:
        if moves[0] == moves[1]:
            return moves[0], None
        locked = (turn, int(old if arm == "old" else learned))
    return moves[locked[1]], locked


@torch.inference_mode()
def match(job):
    seed, config, seat = job
    # The engine is deterministic given the deal seed and complete action prefix.
    # Keep the cache local to one deal, one seat and one deck assignment.
    cache = {}
    results = []
    for name in POLICIES:
        d = et.ENV.reset(seed=seed, match_config=config)
        prefix = ()
        locked = None
        while d is not None:
            if d["actor_seat"] != seat:
                move = et.ENV.heuristic_action(d["id"])
            else:
                if prefix not in cache:
                    cache[prefix] = candidates(d, config)
                move, locked = route(
                    name, d["observation"]["turn"], locked, cache[prefix]
                )
            prefix += (move,)
            t = et.ENV.step(move)
            if t["truncated"]:
                raise ValueError("truncated test game")
            d = t["next"]
        results.append((1 + t["rewards"][seat]) / 2)
    return {"seed": seed, "seat": seat, "scores": results}


def games(args):
    meta = protocol(args)
    panels = et.read(args.run / "evaluation_matches.json")
    if list(panels) != ["seen", "unseen"] or any(len(x) != 72 for x in panels.values()):
        raise ValueError("unexpected panel")
    jobs = [
        (meta["seed"] + j * 10**6 + i, c, s)
        for j, pairs in enumerate(panels.values())
        for i, pair in enumerate(pairs)
        for c, s in paired_configurations(pair)
    ]
    with ProcessPoolExecutor(
        args.workers,
        mp_context=mp.get_context("fork"),
        initializer=setup_games,
        initargs=(args,),
    ) as pool:
        results = []
        for row in pool.map(match, jobs):
            results.append(row)
            if len(results) % 72 == 0:
                print("games per arm", len(results), flush=True)
    if meta != protocol(args):
        raise ValueError("game inputs changed")
    et.persist(args.out / "games.json", {"meta": meta, "rows": results})


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    tasks = {"train": train, "report": report, "games": games}
    p.add_argument("task", choices=list(tasks))
    for opt in ("run", "out", "heads"):
        p.add_argument("--" + opt, type=Path, required=True)
    p.add_argument("--workers", type=int, default=16)
    opts = p.parse_args()
    tasks[opts.task](opts)
