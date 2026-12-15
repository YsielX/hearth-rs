"""Re-evaluate only the prefix actually passed to the learner, on new deals."""

import argparse
import multiprocessing as mp
import random
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from statistics import mean

import exit_transfer as study
from hearth_env.training.combo_curriculum import digest, replay
from hearth_env.training.lookahead import LookaheadPolicy
from hearth_env.training.policies import ModelPolicy
from hearth_env.training.turn_expert import Line, complete, select

# Each step i-1 is permanently archived and was the actor for round i.
ROUNDS = (1, 9, 26, 51, 76, 101, 126)


def snapshot(run, i):
    return run / "snapshots" / f"step-{i - 1:06d}.pt"


def recheck(job):
    i, j, k = job
    g = study.games(study.RUN, i)[j]
    r = g["roots"][k]
    d = replay(study.ENV, g["match"], g["seed"], g["history"][: r["at"]])
    plan = tuple((s["hash"], s["action"]) for s in r["steps"])
    if digest(d) != plan[0][0] or len(r["seeds"]) != 3:
        raise ValueError("different starting position")
    if i not in policies:
        model, _ = study.load_checkpoint(
            snapshot(study.RUN, i), study.CAT, strict_pack=True
        )
        policies[i] = LookaheadPolicy(
            ModelPolicy(model.eval(), study.TENSOR, device="cpu")
        )
    rng = random.Random(study.SEED + i * 10000 + j * 100 + k)
    seeds = r["seeds"] + rng.sample(range(2**61, 2**62), 12)
    groups = [[Line(study.ENV.fork(s), p) for s in seeds] for p in ((), plan)]
    if not complete(
        groups[0] + groups[1], policies[i], g["match"], r["seat"], r["turn"]
    ):
        raise ValueError("unfinished paired rollout")

    def compare(a, b):
        old, proposal = [group[a:b] for group in groups]
        index, _ = select([old, proposal])
        return {
            "advantage": mean(
                y.score - x.score for x, y in zip(old, proposal, strict=True)
            ),
            "accepted": index == 1,
            "wins": sum(x.won_now for x in proposal),
        }

    return {
        "key": job,
        "direct": r["immediate"],
        "seeds": seeds,
        "control_error": max(
            abs(x.score - y) for x, y in zip(groups[0][:3], r["scores"][0], strict=True)
        ),
        "full_plan_gain": mean(r["scores"][r["best"]]) - mean(r["scores"][0]),
        "original": compare(0, 3),
        "fresh": compare(3, 15),
        "trios": [compare(n, n + 3) for n in range(3, 15, 3)],
    }


policies = {}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--run", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--workers", type=int, default=8)
    args = p.parse_args()
    data = study.read(args.out / "data.json")
    tasks = []
    hashes = {i: study.sha(snapshot(args.run, i)) for i in ROUNDS}
    for i in ROUNDS:
        if study.sha(study.labels(args.run, i)) != data["labels"][str(i)]:
            raise ValueError("source labels changed")
        for j, g in enumerate(study.games(args.run, i)):
            for k, r in enumerate(g["roots"]):
                if any(s["action"] != s["greedy"] for s in r["steps"]):
                    tasks.append((i, j, k))
    with ProcessPoolExecutor(
        args.workers,
        mp_context=mp.get_context("fork"),
        initializer=study.init,
        initargs=(args.run, args.out),
    ) as pool:
        rows = []
        for item in pool.map(recheck, tasks):
            rows.append(item)
            if len(rows) % 40 == 0:
                print(len(rows), len(tasks), flush=True)
    if any(study.sha(snapshot(args.run, i)) != h for i, h in hashes.items()):
        raise ValueError("snapshot changed")
    study.persist(args.out / "recheck.json", {"models": hashes, "rows": rows})
    print("max control error", max(r["control_error"] for r in rows))
    for direct in (False, True):
        cases = [r for r in rows if r["direct"] == direct]
        print("direct", direct, len(cases))
        for name in ("original", "fresh"):
            print(
                name,
                sum(r[name]["accepted"] for r in cases),
                mean(r[name]["advantage"] for r in cases),
            )


if __name__ == "__main__":
    main()
