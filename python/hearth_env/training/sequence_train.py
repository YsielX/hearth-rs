"""Search frozen-actor training positions separately from on-policy PPO."""

from __future__ import annotations

import gzip
import json
import random
import traceback

import torch

from . import rollout
from .tensorize import collate, move_batch


def root_job(episode):
    """One training-seat decision per game, biased toward branching positions."""
    if (
        episode.get("split") != "train"
        or episode.get("source") != "adaptive_training"
        or episode.get("truncated")
        or episode.get("error")
        or episode.get("held_out_evaluation")
    ):
        return None
    places, weights = [], []
    for i, step in enumerate(episode["steps"]):
        d = step["decision"]
        obs = d["observation"]
        if (
            d["actor_seat"] not in episode["training_seats"]
            or obs["phase"] == "mulligan"
        ):
            continue
        count = sum(a["kind"] != "concede" for a in d["actions"])
        if count >= 2:
            places.append(i)
            weights.append(min(count, 12) * (1 + obs["self_player"]["mana"]))
    if not places:
        return None
    seed = episode["seed"]
    index = random.Random(seed ^ 0xABB1).choices(places, weights)[0]
    return {
        "seed": seed,
        "match_config": episode["match_config"],
        "prefix": [s["action_index"] for s in episode["steps"][:index]],
        "decision": episode["steps"][index]["decision"],
    }


def _search(job):
    position, actor, options = job
    env = rollout._WORKER_ENV
    seed = position["seed"]
    env.reset(seed=seed, match_config=position["match_config"])
    for index in position["prefix"]:
        env.step(index)
    # Native decision IDs increase across resets within each worker.
    # The public state and the entire legal action list must still match.
    if env.decision != {**position["decision"], "id": env.decision["id"]}:
        raise ValueError(f"search replay mismatch at seed {seed}")
    policy = rollout._policy(
        {"kind": "model", "checkpoint": str(actor), "sequence": options}, seed ^ 0xCA51
    )
    policy.env = env
    seat = env.decision["actor_seat"]
    try:
        _, records = policy.search(
            env.decision, env.match_config["decks"][seat], labels=True
        )
    except (ValueError, RuntimeError):
        return {"error": traceback.format_exc()}
    return {"records": records, "steps": (policy.last_lookahead or {}).get("steps", 0)}


def sequence_losses(logits, prediction, outcomes):
    """Regress Q and distil a soft ranking over just the evaluated actions.

    outcomes[B,A,S] holds paired rollouts. Unsearched actions are NaN.
    Shrink differences to the best by one paired standard error before
    distillation. Ties train the value prediction only.
    """
    mask = outcomes.isfinite().all(dim=-1)
    scores = outcomes.nan_to_num().mean(-1)
    count = mask.sum(-1)
    if not count.all():
        raise ValueError("a sequence target must include a scored action")
    q_loss = (((prediction - scores).square() * mask).sum(-1) / count).mean()
    best = scores.masked_fill(~mask, -torch.inf).argmax(-1)
    rows = torch.arange(len(best), device=best.device)
    delta = outcomes[rows, best, None] - outcomes
    gap = delta.mean(-1)
    if outcomes.shape[-1] > 1:
        gap = gap - delta.std(-1) / outcomes.shape[-1] ** 0.5
    gap = gap.clamp_min(0).masked_fill(~mask, 0)
    weights = (gap.amax(-1) / 0.4).clamp_max(1)
    target = (-gap / 0.12).masked_fill(~mask, -torch.inf).softmax(-1)
    logp = logits.masked_fill(~mask, -torch.inf).log_softmax(-1).masked_fill(~mask, 0)
    policy_loss = -(weights * (target * logp).sum(-1)).mean()
    return q_loss, policy_loss


def train_sequences(
    collector,
    episodes,
    actor,
    path,
    model,
    tensorizer,
    optimizer,
    config,
    *,
    roots,
    options,
    device,
):
    """Each root is replayed from its seed. No search choice enters a PPO trajectory."""
    positions = [job for ep in episodes[:roots] if (job := root_job(ep))]
    jobs = [(p, actor, options) for p in positions]
    records = []
    stats = {
        "roots": 0,
        "prefixes": 0,
        "actions": 0,
        "steps": 0,
        "errors": 0,
        "updates": 0,
    }
    path.parent.mkdir(exist_ok=True)
    with gzip.open(path, "wt", compresslevel=2) as stream:
        for pos, result in zip(
            positions, collector.executor.map(_search, jobs), strict=True
        ):
            print(json.dumps({**pos, **result}, separators=(",", ":")), file=stream)
            if "error" in result:
                stats["errors"] += 1
                collector.failures += 1
                if collector.failures > collector.max_failures:
                    raise RuntimeError(f"sequence failure at {path}: {result['error']}")
                continue
            stats["steps"] += result["steps"]
            if result["records"]:
                stats["roots"] += 1
            for record in result["records"]:
                d = record["decision"]
                deck = pos["match_config"]["decks"][d["actor_seat"]]
                records.append((tensorizer.encode(d, deck), record["outcomes"]))
                stats["actions"] += len(record["outcomes"])
    stats["prefixes"] = len(records)
    if positions and stats["errors"] == len(positions):
        raise RuntimeError(f"all sequence searches failed, see {path}")
    if not records:
        return stats
    # Accumulate one clipped auxiliary update irrespective of search width.
    model.eval()
    optimizer.zero_grad(set_to_none=True)
    for start in range(0, len(records), 32):
        chunk = records[start : start + 32]
        batch = move_batch(collate([item for item, _ in chunk]), device)
        logits, _, pred = model.evaluate(batch, sequence=True)
        targets = logits.new_full((*logits.shape, options["samples"]), float("nan"))
        for row, (_, scores) in enumerate(chunk):
            targets[row, list(scores)] = logits.new_tensor(list(scores.values()))
        q, pi = sequence_losses(logits, pred["sequence"], targets)
        fraction = len(chunk) / len(records)
        ((q + pi) * fraction).backward()
        for key, loss in (("q_loss", q), ("policy_loss", pi)):
            stats[key] = stats.get(key, 0) + float(loss.detach()) * fraction
    torch.nn.utils.clip_grad_norm_(
        model.parameters(), config.grad_clip, error_if_nonfinite=True
    )
    optimizer.step()
    optimizer.zero_grad(set_to_none=True)
    stats["updates"] = 1
    return stats
