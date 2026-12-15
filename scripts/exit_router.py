"""Offline paired terminal outcomes for deciding between two frozen policy heads."""

from __future__ import annotations

import argparse
import multiprocessing as mp
import random
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import exit_transfer as et
import torch
from exit_heads import SplitPolicy, load_actor
from hearth_env.training.distribution import policy_logits
from hearth_env.training.tensorize import collate

SPLITS = {"train": (101, 200), "dev": (201, 225), "test": (226, 250)}
PARTS = 4
VERSION = 1


def actor_path(args):
    return args.heads / "split0" / "heads.pt"


def setup(args):
    global MODEL, HEAD
    et.init(args.run, args.out)
    MODEL = load_actor(actor_path(args), et.CAT).requires_grad_(False).eval()
    HEAD = MODEL.action_scorer
    if not isinstance(HEAD, SplitPolicy) or MODEL.config.allow_concede:
        raise ValueError("requires a split policy without concede")


def evaluate(decisions, match):
    """Both action distributions, from the same public observation and legal set."""
    b = collate(
        [et.TENSOR.encode(d, match["decks"][d["actor_seat"]]) for d in decisions]
    )
    if any(d["observation"]["phase"] == "mulligan" for d in decisions):
        raise ValueError("use shared mulligan scorer for opening hands")
    action, state = MODEL.action_features(b)
    logits = torch.stack(
        [policy_logits(h(action).squeeze(-1), b) for h in (HEAD.normal, HEAD.special)],
        1,
    )
    return logits, state, action


def describe(logits, state, action):
    """Public features at disagreement only. No world, round or search information."""
    best = logits.argmax(-1)
    if best[0] == best[1]:
        raise ValueError("need a disagreement")
    prob = logits.softmax(-1)
    top = prob.topk(2).values
    gap = logits.max(-1).values - logits[[0, 1], best.flip(0)]
    entropy = -(prob * prob.clamp_min(1e-30).log()).sum(-1)
    gate = HEAD.gate(state).sigmoid()
    confidence = torch.cat(
        [
            gate,
            top[:, 0],
            top[:, 0] - top[:, 1],
            gap,
            entropy,
            (prob[0] - prob[1]).abs().sum().view(1),
        ]
    )
    diff = action[best[1], HEAD.width :] - action[best[0], HEAD.width :]
    return torch.cat([confidence, state, diff])


def worlds(i, j, k):
    n = 4 if i >= SPLITS["test"][0] else 2
    return random.Random(2026121400000000 + i * 10000 + j * 10 + k).sample(
        range(2**61, 2**62), n
    )


def own(d, seat, turn):
    return d is not None and (d["actor_seat"], d["observation"]["turn"]) == (seat, turn)


def outcomes(env, match, seeds, moves):
    """One intervention through turn end. Same normal continuation for both seats."""
    d = env.decision
    seat, turn = d["actor_seat"], d["observation"]["turn"]
    branches = [env.fork(seed) for seed in seeds for _ in moves]
    key = et.digest(d)
    if any(et.digest(b.decision) != key for b in branches):
        raise ValueError("fork changed the public information set")
    scores = [None] * len(branches)
    now = [False] * len(branches)
    active = list(range(len(branches)))
    choices = moves * len(seeds)
    steps = 0
    while active:
        remaining = []
        for idx, move in zip(active, choices, strict=True):
            b = branches[idx]
            current = own(b.decision, seat, turn)
            t = b.step(move)
            steps += 1
            if t["truncated"]:
                return None
            if t["next"] is None:
                scores[idx] = (1.0 + t["rewards"][seat]) / 2
                now[idx] = current and scores[idx] == 1
            else:
                remaining.append(idx)
        active = remaining
        if active:
            ds = [branches[idx].decision for idx in active]
            logits, _, _ = evaluate(ds, match)
            ids = [
                idx % 2 if own(d, seat, turn) else 0
                for idx, d in zip(active, ds, strict=True)
            ]
            choices = logits[range(len(ids)), ids].argmax(-1).tolist()
    return {"scores": scores, "wins_now": now, "steps": steps}


def observe(i, j, k, g, r):
    d = et.replay(et.ENV, g["match"], g["seed"], g["history"][: r["at"]])
    seat, turn = r["seat"], r["turn"]
    if not own(d, seat, turn) or et.digest(d) != r["steps"][0]["hash"]:
        raise ValueError("replay mismatch")
    prefix = []
    while own(d, seat, turn):
        logits, state, action = evaluate([d], g["match"])
        moves = logits[0].argmax(-1).tolist()
        if moves[0] != moves[1]:
            x = describe(logits[0], state[0], action[0])
            seeds = worlds(i, j, k)
            if set(seeds).intersection(r["seeds"]):
                raise ValueError("reused search seeds")
            result = outcomes(et.ENV, g["match"], seeds, moves)
            if result is None:
                return {"status": "truncated"}
            return dict(
                status="paired",
                features=x,
                prefix=prefix,
                moves=moves,
                seeds=seeds,
                digest=et.digest(d),
                **result,
            )
        prefix.append(moves[0])
        t = et.ENV.step(moves[0])
        if t["truncated"]:
            return {"status": "truncated"}
        d = t["next"]
    return {"status": "agree"}


def shard_path(out, i, part):
    return out / "shards" / f"{i:06d}-{part}.pt"


@torch.inference_mode()
def collect_part(job):
    i, part, source, actor = job
    path = shard_path(et.OUT, i, part)
    meta = {"version": VERSION, "i": i, "part": part, "source": source, "actor": actor}
    if path.exists():
        data = torch.load(path, weights_only=True)
        if data["meta"] != meta:
            raise ValueError("changed input")
        rows = data["rows"]
    else:
        rows = []
        for j, g in enumerate(et.games(et.RUN, i)):
            if j % PARTS != part or g["mode"] == "reserve":
                continue
            for k, r in enumerate(g["roots"]):
                try:
                    rec = observe(i, j, k, g, r)
                except RuntimeError as exc:
                    if not any(
                        t in str(exc)
                        for t in ("script error:", "effect resolution exceeded")
                    ):
                        raise
                    rec = {"status": "error", "reason": str(exc)}
                rec.update(key=[i, j, k], game_seed=g["seed"], mode=g["mode"])
                rows.append(rec)
        if et.sha(et.labels(et.RUN, i)) != source:
            raise ValueError("source changed")
        tmp = path.with_suffix(".tmp")
        torch.save({"meta": meta, "rows": rows}, tmp)
        tmp.replace(path)
    return (
        len(rows),
        sum(r["status"] == "paired" for r in rows),
        sum(r.get("steps", 0) for r in rows),
    )


def collect(args):
    (args.out / "shards").mkdir(parents=True, exist_ok=True)
    actor = et.sha(actor_path(args))
    jobs = [
        (i, part, et.sha(et.labels(args.run, i)), actor)
        for i in range(args.start, args.end + 1)
        for part in range(PARTS)
    ]
    jobs = [job for job in jobs if job[1] != 3]  # reserve only
    random.Random(41).shuffle(jobs)
    start = time.monotonic()
    with ProcessPoolExecutor(
        args.workers,
        mp_context=mp.get_context("fork"),
        initializer=setup,
        initargs=(args,),
    ) as pool:
        n = count = steps = 0
        for idx, (size, paired, cost) in enumerate(pool.map(collect_part, jobs), 1):
            n += size
            count += paired
            steps += cost
            if idx % 10 == 0 or idx == len(jobs):
                print(
                    idx,
                    len(jobs),
                    n,
                    count,
                    steps,
                    round(time.monotonic() - start, 1),
                    flush=True,
                )
    if et.sha(actor_path(args)) != actor:
        raise ValueError("changed weights")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("task", choices=["collect"])
    for key in ("run", "heads", "out"):
        p.add_argument("--" + key, type=Path, required=True)
    p.add_argument("--workers", type=int, default=16)
    p.add_argument("--start", type=int, default=101)
    p.add_argument("--end", type=int, default=250)
    args = p.parse_args()
    collect(args)


if __name__ == "__main__":
    main()
