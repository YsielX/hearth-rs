"""Compare the shared policy with a learned mixture and a frozen residual."""

from __future__ import annotations

import argparse
import copy
import json
import multiprocessing as mp
import random
import shutil
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import exit_transfer as et
import torch
import torch.nn.functional as F
from exit_heads import install, load_actor
from exit_mixture import SEEDS, schedules
from hearth_env.training.tensorize import collate

KINDS = ("shared", "split", "residual")
OFFSETS = (60000000, 70000000, 80000000)
FIRST, LAST = 189, 214


def prepare(a):
    meta = et.read(a.mix / "data.json")
    ref = et.read(a.mix / "report.json")
    if meta["anchor"] != et.sha(a.run / "initial.pt") or meta["source"] != et.sha(
        a.cache / "data.json"
    ):
        raise ValueError("source changed")
    a.out.mkdir(parents=True, exist_ok=True)
    if (a.out / "data.json").exists():
        raise FileExistsError(a.out)
    shutil.copyfile(a.run / "initial.pt", a.out / "base.pt")
    for rep in range(len(SEEDS)):
        old = f"r{rep}-p050"
        dest = a.out / f"shared{rep}"
        dest.mkdir(exist_ok=True)
        if not (dest / "model.pt").exists():
            shutil.copyfile(a.mix / old / "model.pt", dest / "model.pt")
        if et.sha(dest / "model.pt") != ref["models"][old]:
            raise ValueError("different shared policy")
        shutil.copyfile(a.mix / old / "inputs.json", dest / "inputs.json")
    old_seeds, new_seeds = set(), set()
    tasks, hard = [], []
    hashes = {}
    for i in range(1, LAST + 1):
        hashes[i] = et.sha(et.labels(a.run, i))
        if i < FIRST and hashes[i] != meta["labels"][str(i)]:
            raise ValueError("source records changed")
        for j, g in enumerate(et.games(a.run, i)):
            if "seed" not in g:
                continue
            if i < FIRST:
                old_seeds.add(g["seed"])
                continue
            new_seeds.add(g["seed"])
            for k, r in enumerate(g["roots"]):
                if r["immediate"]:
                    if len(set(r["seeds"])) != 3 or r["turn_wins"][r["best"]] != 3:
                        raise ValueError("invalid label")
                    tasks.append((i, j, k))
                    if any(s["action"] != s["greedy"] for s in r["steps"]):
                        hard.append((i, j, k))
    if new_seeds & old_seeds:
        raise ValueError("test leak")
    dev = [x["key"] for x in et.read(a.mix / "turns.json")["rows"] if x["correction"]]
    et.persist(
        a.out / "data.json",
        {
            "anchor": meta["anchor"],
            "schedule": meta["schedule"],
            "labels": hashes,
            "cache": meta["source"],
            "dev": dev,
            "hard": hard,
            "test": tasks,
            "games": len(new_seeds),
            "seeds": SEEDS,
            "offsets": OFFSETS,
        },
    )
    print(
        "games, turns, corrections", len(new_seeds), len(tasks), len(hard), flush=True
    )


def batch_loss(model, anchor, opt, gate_opt, b):
    head = model.action_scorer
    if gate_opt is None:
        return et.learn(model, anchor, opt, et.TENSOR, b)
    # Assignment is used only for training. The gate has its own optimizer,
    # with no gradients to the shared trunk or from the other losses.
    head.teacher = torch.tensor(
        [r["win"] and r["changed"] for r in b for _ in r["moves"]]
    )
    try:
        losses = et.learn(model, anchor, opt, et.TENSOR, b)
        pred = head.gate(head.features).squeeze(1)
        loss = F.binary_cross_entropy_with_logits(
            pred, head.teacher.float(), reduction="none"
        )
        loss = torch.stack(
            [v.mean() for v in loss.split([len(r["moves"]) for r in b])]
        ).mean()
        loss.backward()
        torch.nn.utils.clip_grad_norm_(
            head.gate.parameters(), 1.0, error_if_nonfinite=True
        )
        gate_opt.step()
        gate_opt.zero_grad(set_to_none=True)
        losses["router"] = loss.item()
        return losses
    finally:
        head.teacher = None
        head.features = None


def train_one(job):
    kind, rep, cache = job
    torch.set_num_threads(2)
    seed = SEEDS[rep]
    torch.manual_seed(seed)
    name = kind + str(rep)
    folder = et.OUT / name
    folder.mkdir(exist_ok=True)
    dest = folder / "heads.pt"
    if dest.exists():
        raise FileExistsError(dest)
    meta = et.read(et.OUT / "data.json")
    if meta["cache"] != et.sha(cache / "data.json"):
        raise ValueError("changed cache")
    et.check_anchor()
    batches = schedules(et.records(cache, "train"), seed)[50]
    inputs = et.read(et.OUT / f"shared{rep}" / "inputs.json")
    if [[list(r["key"]) for r in b] for b in batches] != inputs["keys"]:
        raise ValueError("different training schedule")
    path = et.RUN / "initial.pt"
    anchor = load_actor(path, et.CAT).requires_grad_(False)
    model = install(load_actor(path, et.CAT), kind)
    opt = et.make_optimizer(model)
    for group in opt.param_groups[:2]:
        group["lr"] *= 10
    if [g["lr"] for g in opt.param_groups] != inputs["lr"]:
        raise ValueError("different learning rates")
    gate = (
        torch.optim.AdamW(model.action_scorer.gate.parameters(), lr=1e-3)
        if kind == "split"
        else None
    )
    check = collate([et.TENSOR.unpack(r["inputs"][0]) for r in batches[0]])
    with torch.no_grad():
        if not torch.equal(model(check), anchor(check)):
            raise ValueError("new head changed the starting policy")
    inputs.update(
        name=name,
        parameters=sum(p.numel() for p in model.parameters()),
        trainable=sum(p.numel() for p in model.parameters() if p.requires_grad),
        router_lr=1e-3 if gate else None,
    )
    et.persist(folder / "inputs.json", inputs)
    with (folder / "loss.jsonl").open("w") as f:
        for i, b in enumerate(batches, 1):
            losses = batch_loss(model, anchor, opt, gate, b)
            print(
                json.dumps({"step": i, **losses}, allow_nan=False), file=f, flush=True
            )
            if i % 32 == 0:
                print(name, i, flush=True)
    if kind == "residual":
        for key, value in anchor.state_dict().items():
            target = key.replace("action_scorer.", "action_scorer.base.")
            if not torch.equal(value, model.state_dict()[target]):
                raise ValueError(f"base changed: {key}")
    tmp = dest.with_suffix(".tmp")
    torch.save(
        {"variant": kind, "anchor": meta["anchor"], "state": model.state_dict()}, tmp
    )
    tmp.replace(dest)
    restored = load_actor(dest, et.CAT)
    with torch.no_grad():
        if not torch.equal(restored(check), model(check)):
            raise ValueError("checkpoint failed to reproduce policy")
    return name, et.sha(dest)


def train(a):
    jobs = [(k, i, a.cache) for i in range(len(SEEDS)) for k in KINDS[1:]]
    with ProcessPoolExecutor(
        a.workers,
        initializer=et.init,
        initargs=(a.run, a.out),
        mp_context=mp.get_context("fork"),
    ) as pool:
        for result in pool.map(train_one, jobs):
            print(*result, flush=True)


def actors():
    return ["initial"] + [f"{kind}{rep}" for kind in KINDS for rep in range(len(SEEDS))]


def init_turns(run, out, diagnose):
    et.live_init(run, out, actors())
    if diagnose:
        for i in range(len(SEEDS)):
            for phase in ("normal", "special"):
                policy = copy.deepcopy(et.POLICIES[f"split{i}"])
                policy.base.model.action_scorer.force = phase == "special"
                et.POLICIES[f"{phase}{i}"] = policy


def turn(task):
    key, fresh = task
    seeds = None
    if fresh:
        i, j, k = key
        seeds = random.Random(20261214 + 10000 * i + 100 * j + k).sample(
            range(2**61, 2**62), 3
        )
    row = et.test_turn(key, branch_seeds=seeds, diagnostics=True)
    if seeds is not None:
        row["seeds"] = seeds
    return row


def pick(rows):
    scores = {
        k: [sum(all(r["scores"][k + str(i)]) for r in rows) for i in range(len(SEEDS))]
        for k in KINDS
    }
    return max(KINDS[1:], key=lambda k: sum(scores[k])) + "0", scores


def extra_panel(run):
    """All newly available corrections through the next scheduled checkpoint."""
    rows = []
    labels = {}
    for i in range(LAST + 1, 226):
        labels[str(i)] = et.sha(et.labels(run, i))
        for j, g in enumerate(et.games(run, i)):
            for k, r in enumerate(g["roots"]):
                if r["immediate"] and any(
                    s["action"] != s["greedy"] for s in r["steps"]
                ):
                    rows.append([i, j, k])
    return {"labels": labels, "test": rows, "hard": rows}


def evaluate(a):
    metadata = et.read(a.out / "data.json")
    choose = a.op == "choose"
    followup = a.op == "extra"
    if followup:
        metadata = extra_panel(a.run)
    paths = {n: et.model_path(a.run, a.out, n) for n in actors()}
    hashes = {n: et.sha(p) for n, p in paths.items()}
    if not choose and et.read(a.out / "selection.json")["models"] != hashes:
        raise ValueError("changed checkpoint after selection")
    tasks = metadata["dev" if choose else "test"]
    for i in {key[0] for key in tasks}:
        if et.sha(et.labels(a.run, i)) != metadata["labels"][str(i)]:
            raise ValueError("changed labels")
    with ProcessPoolExecutor(
        a.workers,
        initializer=init_turns,
        initargs=(a.run, a.out, not choose),
        mp_context=mp.get_context("fork"),
    ) as pool:
        rows = []
        for row in pool.map(turn, [(key, False) for key in tasks]):
            rows.append(row)
            if not choose and len(rows) % 50 == 0:
                print("turns", len(rows), flush=True)
        report = {"models": hashes, "rows": rows}
        if choose:
            report["name"], report["counts"] = pick(rows)
            path = a.out / "selection.json"
        else:
            if [r["key"] for r in rows if r["correction"]] != metadata["hard"]:
                raise ValueError("incorrect held-out panel")
            report["fresh"] = list(
                pool.map(turn, [(key, True) for key in metadata["hard"]])
            )
            if followup:
                report["labels"] = metadata["labels"]
            path = a.out / ("extra.json" if followup else "turns.json")
    if hashes != {n: et.sha(p) for n, p in paths.items()}:
        raise ValueError("checkpoint changed during evaluation")
    et.persist(path, report)
    print(report["name"] if choose else path)


def init_router(run, out):
    et.live_init(run, out, [f"split{i}" for i in range(len(SEEDS))])
    for i in range(len(SEEDS)):
        policy = et.POLICIES.pop(f"split{i}")
        for mode in ("hard", "equal"):
            alt = copy.deepcopy(policy)
            alt.base.model.action_scorer.mixing = mode
            et.POLICIES[mode + str(i)] = alt


def router(a):
    original = et.read(a.out / "turns.json")
    extra = et.read(a.out / "extra.json")
    for i in range(len(SEEDS)):
        key = f"split{i}"
        if et.sha(et.model_path(a.run, a.out, key)) != original["models"][key]:
            raise ValueError("changed split model")
    tasks = [r["key"] for r in original["rows"] + extra["rows"] if r["correction"]]
    with ProcessPoolExecutor(
        a.workers,
        initializer=init_router,
        initargs=(a.run, a.out),
        mp_context=mp.get_context("fork"),
    ) as pool:
        results = {"models": original["models"]}
        for label in ("rows", "fresh"):
            results[label] = list(
                pool.map(turn, [(t, label == "fresh") for t in tasks])
            )
    et.persist(a.out / "router.json", results)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "op", choices=("prepare", "train", "choose", "turns", "extra", "router")
    )
    for n in ("out", "run", "mix", "cache"):
        p.add_argument("--" + n, type=Path, required=True)
    p.add_argument("--workers", type=int, default=6)
    a = p.parse_args()
    {"prepare": prepare, "train": train, "router": router}.get(a.op, evaluate)(a)


if __name__ == "__main__":
    main()
