"""Low-memory paired game scoring for frozen ExIt study arms."""

from __future__ import annotations

import argparse
import multiprocessing as mp
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from statistics import mean

import torch
from exit_heads import load_actor
from exit_transfer import games, model_path, persist, read, sha
from hearth_env import HearthEnv
from hearth_env.training.catalog import CardCatalog
from hearth_env.training.evaluate import paired_configurations
from hearth_env.training.rollout import model_policy
from hearth_env.training.tensorize import Tensorizer

SEARCH = {
    "candidates": 12,
    "samples": 1,
    "margin": 0.0,
    "reply": True,
    "reply_from_hand": False,
    "guess": False,
}


def setup(run):
    global env, cat, cache
    torch.set_num_threads(1)
    cache = {}
    env = HearthEnv("data", games(run, 1)[0]["match"], history_limit=None)
    cat = CardCatalog.build(env.card_catalog, env.pack_hash)


def choose_policy(path, seed, search):
    if path not in cache:
        m = load_actor(path, cat)
        cache[path] = (m, Tensorizer(cat, m.config))
    p = model_policy(*cache[path], {"lookahead": SEARCH if search else None}, seed)
    if search:
        p.env = env
    return p


@torch.no_grad()
def work(job):
    path, search, config, seat, seed, opponent = job
    model = choose_policy(path, seed ^ (seat << 32), search)
    other = (
        choose_policy(opponent, seed ^ ((1 - seat) << 32), False) if opponent else None
    )
    d = env.reset(seed=seed, match_config=config)
    while d is not None:
        s = d["actor_seat"]
        p = model if s == seat else other
        a = p.choose(d, config["decks"][s]) if p else env.heuristic_action(d["id"])
        tr = env.step(a)
        if tr["truncated"]:
            raise RuntimeError("game truncated")
        d = tr["next"]
    return (1.0 + tr["rewards"][seat]) / 2


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--run", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--arms", nargs="+", required=True)
    p.add_argument("--start", default=0, type=int)
    p.add_argument("--groups", default=72, type=int)
    p.add_argument("--workers", default=16, type=int)
    p.add_argument("--search", action="store_true")
    p.add_argument("--opponent", type=Path)
    p.add_argument("--seed-offset", type=int, default=0)
    args = p.parse_args()
    panels = read(args.run / "evaluation_matches.json")
    seed = (
        read(args.run / "manifest.json")["arguments"]["seed"]
        + 10**12
        + args.seed_offset
    )
    if not 0 <= args.start < args.groups <= min(map(len, panels.values())):
        p.error("invalid schedule indices")
    tag = (
        ("look" if args.search else "plain")
        + f"-{args.start}-{args.groups}-{args.seed_offset}"
        + ("-fixed" if args.opponent else "")
    )
    with ProcessPoolExecutor(
        args.workers,
        mp_context=mp.get_context("fork"),
        initializer=setup,
        initargs=(args.run,),
    ) as pool:
        for name in args.arms:
            path = model_path(args.run, args.out, name)
            result = {
                "name": name,
                "sha": sha(path),
                "seed": seed,
                "offset": args.start,
                "groups": args.groups,
                "opponent": sha(args.opponent) if args.opponent else "heuristic",
                "search": SEARCH if args.search else None,
                "panels": {},
            }
            dest = args.out / "games" / f"{name}-{tag}.json"
            for j, (panel, deck_pairs) in enumerate(panels.items()):
                jobs = [
                    (
                        path,
                        args.search,
                        config,
                        seat,
                        seed + j * 10**6 + i,
                        args.opponent,
                    )
                    for i in range(args.start, args.groups)
                    for config, seat in paired_configurations(deck_pairs[i])
                ]
                scores = []
                for s in pool.map(work, jobs):
                    scores.append(s)
                    if args.search and len(scores) % 32 == 0:
                        print(name, panel, len(scores), flush=True)
                if len(scores) != 4 * (args.groups - args.start):
                    raise ValueError("incomplete games")
                result["panels"][panel] = {
                    "scores": scores,
                    "score": mean(scores),
                    "pair_scores": [
                        mean(scores[k : k + 4]) for k in range(0, len(scores), 4)
                    ],
                }
                if sha(path) != result["sha"]:
                    raise ValueError("changed model")
                persist(dest, result)
                print(name, panel, sum(scores), len(scores), flush=True)


if __name__ == "__main__":
    main()
