"""Diagnose paired turn regressions by replacing only the first disagreement."""

import argparse
import multiprocessing as mp
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import exit_transfer as study
from exit_mixture import SEEDS, name


def step_test(job):
    row, model = job
    i, j, k = row["key"]
    game = study.games(study.RUN, i)[j]
    root = game["roots"][k]
    seat = root["seat"]
    deck = game["match"]["decks"][seat]
    d = study.replay(
        study.ENV, game["match"], game["seed"], game["history"][: root["at"]]
    )
    if study.digest(d) != root["steps"][0]["hash"]:
        raise ValueError("different root")
    before = all(row["scores"]["initial"])
    winner, loser = ("initial", model) if before else (model, "initial")

    def play(actor, helper=None):
        # Same grouping of hidden worlds as the independent turn test.
        result = [False] * 3
        exchanged = [None] * 3
        active = [(n, study.ENV.fork(s)) for n, s in enumerate(root["seeds"])]
        for t in range(128):
            if not active:
                return result, exchanged
            obs = [(branch.decision, deck) for _, branch in active]
            actor_logits, _ = study.POLICIES[actor]._forward(obs)
            if helper and any(exchanged[n] is None for n, _ in active):
                helper_logits, _ = study.POLICIES[helper]._forward(obs)
            remaining = []
            for pos, (n, b) in enumerate(active):
                action = int(actor_logits[pos].argmax())
                if helper and exchanged[n] is None:
                    other = int(helper_logits[pos].argmax())
                    if other != action:
                        exchanged[n] = {"at": t, "from": action, "to": other}
                        action = other
                tr = b.step(action)
                if tr["truncated"]:
                    raise ValueError("truncated")
                nxt = tr["next"]
                if nxt is None:
                    result[n] = tr["rewards"][seat] == 1
                elif (
                    nxt["actor_seat"] == seat
                    and nxt["observation"]["turn"] == root["turn"]
                ):
                    remaining.append((n, b))
            active = remaining
        raise ValueError("turn step limit")

    for actor in (winner, loser):
        if play(actor)[0] != row["scores"][actor]:
            raise ValueError("could not reproduce original scores")
    scores, swaps = play(loser, winner)
    return {
        "key": row["key"],
        "winner": winner,
        "loser": loser,
        "scores": scores,
        "swaps": swaps,
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--run", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--workers", type=int, default=6)
    a = p.parse_args()
    sel = study.read(a.out / "selection.json")
    data = study.read(a.out / "turns.json")
    models = [name(i, sel["rate"]) for i in range(len(SEEDS))]
    actors = ["initial", *models]
    if any(
        study.sha(study.model_path(a.run, a.out, n)) != data["models"][n]
        for n in actors
    ):
        raise ValueError("changed actor")
    jobs = [
        (r, n)
        for r in data["rows"]
        if r["correction"]
        for n in models
        if all(r["scores"][n]) != all(r["scores"]["initial"])
    ]
    with ProcessPoolExecutor(
        a.workers,
        mp_context=mp.get_context("fork"),
        initializer=study.live_init,
        initargs=(a.run, a.out, actors),
    ) as pool:
        results = list(pool.map(step_test, jobs))
    study.persist(a.out / "first-step.json", results)
    for side in ("winner", "loser"):
        cases = [r for r in results if r[side] == "initial"]
        print(
            "initial",
            side,
            "rescued",
            sum(all(r["scores"]) for r in cases),
            "of",
            len(cases),
        )


if __name__ == "__main__":
    main()
