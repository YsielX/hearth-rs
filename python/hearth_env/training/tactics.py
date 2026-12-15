"""Replay and score the fixed, public single-turn combination diagnostics."""

from __future__ import annotations

import argparse
import hashlib
import json
import time
from collections import defaultdict
from pathlib import Path

from hearth_env import HearthEnv

from . import rollout

FIXTURES = Path(__file__).resolve().parents[2] / "tests" / "fixtures"


def cases(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines()]


def position(env, case):
    if case["pack"] != env.pack_hash:
        raise ValueError("fixture pack changed")
    env.reset(seed=case["seed"], match_config=case["match_config"])
    for index in case["prefix"]:
        env.step(index)
    if env.decision["actor_seat"] != 0:
        raise ValueError("unexpected starting seat")
    return env.decision["observation"]["turn"]


def play(env, case, policy=None):
    """With no policy verify a witness. A model may use any legal winning line."""
    turn = position(env, case)
    if policy is not None:
        policy.env = env
    actions = []
    searched = 0
    while len(actions) < 64:
        d = env.decision
        if d["actor_seat"] != 0 or d["observation"]["turn"] != turn:
            break
        if policy is None:
            index = case["solution"][len(actions)]
        else:
            index = policy.choose(d, case["match_config"]["decks"][0])
            searched += (getattr(policy, "last_lookahead", None) or {}).get("steps", 0)
        actions.append(index)
        if d["actions"][index]["kind"] == "end_turn":
            break
        result = env.step(index)
        if result["next"] is None:
            return result["rewards"][0] == 1, actions, searched
    return False, actions, searched


def _score(job):
    case, arm, checkpoint, options = job
    spec = {"kind": "model", "checkpoint": checkpoint}
    if arm != "plain":
        spec[arm] = options
    policy = rollout._policy(spec, case["seed"])
    start = time.monotonic()
    won, actions, steps = play(rollout._WORKER_ENV, case, policy)
    return {
        "arm": arm,
        "scenario": case["scenario"],
        "seed": case["seed"],
        "won": won,
        "actions": actions,
        "search_steps": steps,
        "seconds": time.monotonic() - start,
    }


def verify(env, rows):
    for case in rows:
        won, actions, _ = play(env, case)
        if not won or actions != case["solution"]:
            raise ValueError(f"invalid witness: {case['scenario']} seed {case['seed']}")


def summarize(results):
    summary = {}
    for arm in sorted({r["arm"] for r in results}):
        counts = defaultdict(int)
        subset = [r for r in results if r["arm"] == arm]
        for row in subset:
            counts[row["scenario"]] += row["won"]
        summary[arm] = {
            "by_scenario": counts,
            "solved": sum(counts.values()),
            "total": len(subset),
            "search_steps": sum(r["search_steps"] for r in subset),
        }
    return summary


def plain_score(collector, checkpoint, rows):
    jobs = [(case, "plain", str(checkpoint), {}) for case in rows]
    return summarize(list(collector.executor.map(_score, jobs)))["plain"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--data", default="data")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--cases", type=Path, default=FIXTURES / "combos.jsonl")
    parser.add_argument(
        "--arms",
        nargs="+",
        choices=("plain", "lookahead", "sequence"),
        default=["plain", "lookahead", "sequence"],
    )
    parser.add_argument("--samples", type=int, default=1)
    parser.add_argument("--width", type=int, default=6)
    parser.add_argument("--depth", type=int, default=6)
    parser.add_argument("--budget", type=int, default=256)
    args = parser.parse_args()
    rows = cases(args.cases)
    env = HearthEnv(args.data, rows[0]["match_config"], history_limit=None)
    verify(env, rows)
    digest = hashlib.sha256(args.checkpoint.read_bytes()).hexdigest()
    options = {
        "plain": {},
        "lookahead": {"samples": args.samples},
        "sequence": {
            "width": args.width,
            "depth": args.depth,
            "budget": args.budget,
            "samples": args.samples,
        },
    }
    jobs = [
        (case, arm, str(args.checkpoint), options[arm])
        for arm in args.arms
        for case in rows
    ]
    with rollout.ParallelCollector(
        args.data, rows[0]["match_config"], workers=args.workers, history_limit=None
    ) as pool:
        results = list(pool.executor.map(_score, jobs))
    if hashlib.sha256(args.checkpoint.read_bytes()).hexdigest() != digest:
        raise ValueError("checkpoint changed during evaluation")
    summary = summarize(results)
    print(json.dumps(summary, indent=2))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(
            {
                "checkpoint": str(args.checkpoint),
                "sha256": digest,
                "engine": env.engine_build,
                "pack": env.pack_hash,
                "options": options,
                "summary": summary,
                "cases_sha256": hashlib.sha256(args.cases.read_bytes()).hexdigest(),
                "results": results,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
