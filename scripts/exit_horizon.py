"""Vary only the cutoff of the existing teacher on the pre-existing retention probe."""

import argparse
import multiprocessing as mp
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from random import Random

import benchmark_combo_decisions as bench
import exit_transfer as et
import torch
from exit_progress import snapshot
from hearth_env.training import turn_expert as te
from hearth_env.training.policies import ModelPolicy


def setup(run, out):
    et.init(run, out)
    global POLICIES
    POLICIES = {
        i: ModelPolicy(et.load_actor(snapshot(run, i), et.CAT), et.TENSOR, device="cpu")
        for i in (100, 225)
    }


def labels(groups, moves):
    idx, _ = te.select(groups)
    winning = {
        move
        for group, move in zip(groups, moves, strict=True)
        if all(line.env.decision is None and line.score == 1 for line in group)
    }
    return {
        "original_rule": "no_label" if idx is None else moves[idx],
        "unique_win": next(iter(winning)) if len(winning) == 1 else "no_label",
        "scores": [[line.score for line in group] for group in groups],
    }


def extend(lines, expert, match):
    active = [l for l in lines if l.env.decision is not None]
    for _ in range(12):
        if not active:
            return
        ds = [l.env.decision for l in active]
        logits, values = expert._forward(
            [(d, match["decks"][d["actor_seat"]]) for d in ds]
        )
        pending = []
        for l, d, row, value in zip(active, ds, logits, values, strict=True):
            if d["observation"]["turn"] > 15:
                l.score = float(value) * (1 if d["actor_seat"] == 0 else -1)
                continue
            if d["actor_seat"] != 0 or d["observation"]["turn"] != 15:
                raise ValueError("unexpected continuation")
            t = l.env.step(int(row.argmax()))
            if t["truncated"]:
                raise ValueError("truncated")
            if t["next"] is None:
                l.score = float(t["rewards"][0])
            else:
                pending.append(l)
        active = pending
    raise ValueError("incomplete extension")


@torch.inference_mode()
def one(job):
    i, group, pos, expected = job
    actor = POLICIES[i]
    seed, match = group["seed"], group["match"]
    d = et.replay(et.ENV, match, seed, pos["prefix"])
    choices = bench.actions(d)
    lookup = {v: k for k, v in choices.items()}
    rng = Random(20261214 + seed)
    opt = te.Budget()
    expert = te.SequencePolicy(
        actor,
        seed=te.seed(rng),
        width=opt.width,
        depth=opt.depth,
        budget=opt.budget,
        candidates=opt.candidates,
    )
    plans, _ = te.proposals(et.ENV, expert, match["decks"][0], opt.plans)
    seeds = rng.sample(range(2**60), opt.samples)
    groups = [[te.Line(et.ENV.fork(s), plan) for s in seeds] for plan in plans]
    lines = [l for g in groups for l in g]
    if not te.complete(lines, expert, match, 0, 13):
        raise ValueError("failed to reach cutoff")
    moves = [lookup[g[0].trace[0][1]] for g in groups]
    if set(moves) != set(choices) or any(
        len({l.trace[0][1] for l in g}) != 1 for g in groups
    ):
        raise ValueError("mismatched actions")
    early = labels(groups, moves)
    extend(lines, expert, match)
    late = labels(groups, moves)
    if (
        early["original_rule"] != expected["teacher"]
        or late["unique_win"] != expected["extended"]
    ):
        raise ValueError("did not reproduce the benchmark")
    return {
        "iteration": i,
        "seed": seed,
        "label": pos["label"],
        "moves": moves,
        "early": early,
        "late": late,
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--run", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--workers", type=int, default=4)
    a = p.parse_args()
    ref = et.read(a.out / "teacher.json")
    jobs = []
    for r in ref["results"]:
        i = r["iteration"]
        if r["sha256"] != et.sha(snapshot(a.run, i)):
            raise ValueError("wrong snapshot")
        expected = {(u["seed"], u["label"]): u for u in r["records"]}
        jobs.extend(
            (i, g, v, expected[g["seed"], v["label"]])
            for g in ref["groups"]
            for v in g["rows"]
            if len(v["winning"]) == 1
        )
    with ProcessPoolExecutor(
        a.workers,
        mp_context=mp.get_context("fork"),
        initializer=setup,
        initargs=(a.run, a.out),
    ) as pool:
        rows = list(pool.map(one, jobs))
    for i in (100, 225):
        for label in ("keep", "freeze"):
            panel = [r for r in rows if r["iteration"] == i and r["label"] == label]
            for cutoff in ("early", "late"):
                print(
                    i,
                    label,
                    cutoff,
                    *[
                        dict(Counter(r[cutoff][k] for r in panel))
                        for k in ("original_rule", "unique_win")
                    ],
                )
    et.persist(
        a.out / "horizon.json", {"source": et.sha(a.out / "teacher.json"), "rows": rows}
    )


if __name__ == "__main__":
    main()
