"""Distil verified turns into individual decisions sharing one representation."""

from __future__ import annotations

from statistics import mean

import torch
from torch.nn import functional as F

from .distribution import policy_logits
from .tensorize import collate


def make_optimizer(model):
    # Preserve the existing semantic features while allowing credit to reach them.
    groups = [[], [], []]
    for name, p in model.named_parameters():
        if name.startswith(("clocks.", "turn_memory.")):
            group = 2
        elif name.startswith(("action_scorer.", "sequence_head.", "value_head.")):
            group = 1
        else:
            group = 0
        groups[group].append(p)
    return torch.optim.AdamW(
        [{"params": g, "lr": lr} for g, lr in zip(groups, (2e-6, 2e-5, 3e-4))]
    )


def extract(game, root):
    """Detach compressed public inputs from the human-readable audit record."""
    idx = root["best"]
    direct = root["immediate"]
    steps = root["steps"]
    if idx is None:
        if direct or len(steps) != 1 or steps[0]["action"] is not None:
            raise ValueError("invalid tied root")
        q = None
    else:
        scores = root["scores"][idx]
        n = len(root["seeds"])
        if len(set(root["seeds"])) != n or len(scores) != n or n < 2:
            raise ValueError("invalid validation samples")
        if direct and (root["turn_wins"][idx] != n or any(v != 1 for v in scores)):
            raise ValueError("unverified turn win")
        q = mean(scores)
        if not direct and q <= mean(root["scores"][0]):
            raise ValueError("unverified improvement")
    changed = any(s["action"] != s["greedy"] for s in steps)
    return {
        "inputs": [s.pop("packed") for s in steps],
        "moves": [s["action"] for s in steps],
        "clocks": root["clocks"],
        "value": game["rewards"][root["seat"]],
        "win": direct,
        "changed": changed,
        "q": q,
    }


def batches(records, limit):
    """Keep all prefixes of a route together in the same gradient update."""
    batch = []
    size = 0
    for rec in records:
        if batch and size + len(rec["inputs"]) > limit:
            yield batch
            batch = []
            size = 0
        batch.append(rec)
        size += len(rec["inputs"])
    if batch:
        yield batch


def learn(student, anchor, optimizer, tensorizer, records):
    inputs = []
    roots = []
    clocks = []
    rewards = []
    actions = []
    weights = []
    estimates = []
    for record in records:
        roots.append(len(inputs))
        clocks.append(record["clocks"])
        rewards.append(record["value"])
        for buf, a in zip(record["inputs"], record["moves"], strict=True):
            item = tensorizer.unpack(buf)
            if item is None:
                raise ValueError("stale tensor encoding")
            inputs.append(item)
            actions.append(-1 if a is None else a)
            # Every verified immediate line is a direct demonstration,
            # even with equal eventual game outcomes. Emphasize corrections.
            w = 1.0 if record["win"] else 0.6
            if not record["changed"]:
                w *= 0.15
            weights.append(w if a is not None else 0.0)
            estimates.append(record["q"] or 0.0)
    batch = collate(inputs)
    # Use evaluation-mode attention/dropout for stable student/teacher KL;
    # gradients reach the whole student, never the frozen anchor.
    student.eval()
    with torch.no_grad():
        old, _ = anchor.policy_value(batch)
        prior = policy_logits(old, batch).softmax(-1)
    logits, values, aux = student.evaluate(batch, sequence=True, clocks=True)
    logits = policy_logits(logits, batch)
    indices = torch.arange(len(actions))
    act = torch.tensor(actions)
    if any(
        a != -1 and not batch["action_policy_mask"][i, a] for i, a in enumerate(actions)
    ):
        raise ValueError("action excluded from student policy")
    w = torch.tensor(weights)
    pi = (F.cross_entropy(logits, act, ignore_index=-1, reduction="none") * w).mean()
    q = (
        w
        * (
            aux["sequence"][indices, act.clamp_min(0)] - torch.tensor(estimates)
        ).square()
    ).mean()
    dist = F.kl_div(logits.log_softmax(-1), prior, reduction="batchmean")
    value = F.mse_loss(values[roots], torch.tensor(rewards, dtype=values.dtype))
    losses = []
    for j, key in enumerate(("attack_time", "survival_time", "outcome_time")):
        target = torch.tensor([c[j] for c in clocks])
        losses.append(
            F.cross_entropy(aux[key][roots], target, ignore_index=-1, reduction="sum")
            / (target >= 0).sum().clamp_min(1)
        )
    loss = pi + 0.12 * q + 0.12 * value + 0.05 * sum(losses) + 0.25 * dist
    optimizer.zero_grad(set_to_none=True)
    loss.backward()
    norm = torch.nn.utils.clip_grad_norm_(
        student.parameters(), 1.0, error_if_nonfinite=True
    )
    optimizer.step()
    return {
        key: float(x.detach())
        for key, x in zip(
            (
                "total",
                "policy",
                "q",
                "value",
                "attack",
                "survival",
                "outcome",
                "kl",
                "norm",
            ),
            (loss, pi, q, value, *losses, dist, norm),
            strict=True,
        )
    }


def update(student, anchor, optimizer, tensorizer, results, state, rng):
    records = []
    for game in results:
        for root in game["roots"]:
            records.append(extract(game, root))
    if not records:
        raise ValueError("no usable self-play roots")
    old = state["replay"]
    changed = [r for r in records if r["changed"]]
    wins = [r for r in records if r["win"]]
    # Preserve rare multi-step improvements across sampling iterations.
    extra = rng.sample(old, min(len(old), max(1, len(records) // 4)))
    state["replay"] = (old + [r for r in changed if len(r["moves"]) >= 2])[-256:]
    hard = state["wins"]
    extra += rng.sample(hard, min(len(hard), max(1, len(records) // 8)))
    state["wins"] = (hard + [r for r in wins if r["changed"]])[-128:]
    training = records + extra
    rng.shuffle(training)
    reports = [
        learn(student, anchor, optimizer, tensorizer, b) for b in batches(training, 48)
    ]
    return {
        "roots": len(records),
        "improved": len(changed),
        "direct": len(wins),
        "direct_corrections": sum(r["changed"] for r in wins),
        "multi_step": sum(len(r["moves"]) > 1 for r in changed),
        "policy_targets": sum(len(r["moves"]) for r in records if r["q"] is not None),
        "auxiliary_targets": [
            sum(r["clocks"][j] >= 0 for r in records) for j in range(3)
        ],
        "replayed": len(extra),
        "updates": len(reports),
        "losses": {k: mean(r[k] for r in reports) for k in reports[0]},
    }
