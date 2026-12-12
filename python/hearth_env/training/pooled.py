"""One set of processes that both play the games and compute the gradients.

A learner in a single process uses a few cores however many threads it is
given, and the games it learns from have to be carried to it first. Here every
process keeps the games it played, turns them into experiences itself and
computes the gradient of its own share of each minibatch. The parameters live
in memory all processes share; the caller's process adds the shares up, clips
and takes the optimizer step. Only numbers cross between processes, apart from
the few games that are kept for the record.

The sum of the shares is the gradient ``train_ppo_epochs`` computes for the
same minibatch: each share is weighted by what it holds of the minibatch's
experiences, next states and face-down cards. What differs from the single
process is which experiences meet in a minibatch, since each process deals its
own into the steps of an epoch.
"""

from __future__ import annotations

import json
import math
import random
import signal
import time
import traceback
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import torch

from . import rollout
from .checkpoint import load_checkpoint
from .config import TrainConfig
from .ppo import PPOExperience, PPOMetrics, build_ppo_experiences, ppo_terms
from .rollout import RolloutJob
from .tensorize import Tensorizer, collate
from .trajectory import _for_disk, has_excluded_cards


def parameter_count(model: torch.nn.Module) -> int:
    return sum(parameter.numel() for parameter in model.parameters())


def bind_parameters(model: torch.nn.Module, flat: torch.Tensor) -> None:
    """Make every parameter of ``model`` a view of ``flat``, in order."""
    if flat.numel() != parameter_count(model):
        raise ValueError("the shared parameters are those of another model")
    offset = 0
    for parameter in model.parameters():
        size = parameter.numel()
        parameter.data = flat[offset : offset + size].view(parameter.shape)
        offset += size


def share_parameters(model: torch.nn.Module) -> torch.Tensor:
    """Move the parameters of ``model`` into one tensor in shared memory."""
    flat = torch.cat(
        [parameter.detach().reshape(-1) for parameter in model.parameters()]
    ).share_memory_()
    bind_parameters(model, flat)
    return flat


def drop_caches(model: torch.nn.Module) -> None:
    for module in model.modules():
        if hasattr(module, "drop_caches"):
            module.drop_caches()


class Shard:
    """The experiences one process holds and its share of each minibatch."""

    def __init__(
        self, model: torch.nn.Module, config: TrainConfig, *, index: int = 0
    ) -> None:
        self.model = model
        self.config = config
        self.index = index
        self.experiences: list[PPOExperience] = []
        self.normalized: list[float] = []
        self.chunks: list[list[int]] = []
        # Where each parameter that is trained sits among all of them.
        self.trainable: list[tuple[torch.nn.Parameter, int, int]] = []
        offset = 0
        for parameter in model.parameters():
            size = parameter.numel()
            if parameter.requires_grad:
                self.trainable.append((parameter, offset, offset + size))
            offset += size

    def load(self, experiences: list[PPOExperience]) -> dict[str, list[float]]:
        """Take ``experiences``; what the whole batch's statistics need of them."""
        self.experiences = experiences
        self.normalized, self.chunks = [], []
        return {
            "advantage": [item.advantage for item in experiences],
            "sampled": [bool(item.sampled) for item in experiences],
            "return_value": [item.return_value for item in experiences],
            "old_value": [item.old_value for item in experiences],
        }

    def normalise(self, mean: float, deviation: float) -> None:
        self.normalized = [
            (item.advantage - mean) / max(deviation, 1e-8) for item in self.experiences
        ]

    def _places(self, item: PPOExperience) -> int:
        if self.config.hidden_coefficient <= 0 or item.faces is None:
            return 0
        return int(item.faces.ge(0).sum())

    def plan(self, seed: int, steps: int) -> list[tuple[int, int]]:
        """Deal the experiences into the steps of one epoch.

        Returns, per step, how many experiences and how many face-down cards
        this shard brings to it.
        """
        order = list(range(len(self.experiences)))
        random.Random(seed * 1_000_003 + self.index).shuffle(order)
        count = len(order)
        self.chunks = [
            order[step * count // steps : (step + 1) * count // steps]
            for step in range(steps)
        ]
        return [
            (len(chunk), sum(self._places(self.experiences[i]) for i in chunk))
            for chunk in self.chunks
        ]

    def gradient(
        self, step: int, total: int, places: int, out: torch.Tensor
    ) -> dict[str, Any]:
        """Write this shard's part of the minibatch gradient into ``out``.

        ``total`` and ``places`` are the experiences and face-down cards of
        the whole minibatch, over every shard.
        """
        out.zero_()
        chunk = self.chunks[step]
        if not chunk:
            return {"count": 0}
        config = self.config
        selected = [self.experiences[index] for index in chunk]
        batch = collate([item.encoding[1] for item in selected])
        # As in the single process: dropout would change the likelihood ratios.
        self.model.eval()
        terms = ppo_terms(
            self.model,
            selected,
            batch,
            [self.normalized[index] for index in chunk],
            config,
            device="cpu",
        )
        count = len(chunk)
        loss = (count / total) * (
            terms.policy
            + config.value_coefficient * terms.value
            - config.entropy_coefficient * terms.entropy
        )
        if terms.rows:
            loss = loss + config.transition_coefficient * terms.predicted * (
                terms.rows / total
            )
        asked = terms.guessed["places"]
        if asked != sum(self._places(item) for item in selected):
            raise RuntimeError("face-down cards asked differ from those planned")
        if asked:
            loss = loss + config.hidden_coefficient * terms.hidden * (asked / places)
        gradients = torch.autograd.grad(
            loss, [parameter for parameter, _, _ in self.trainable], allow_unused=True
        )
        used = []
        for (_, start, end), gradient in zip(self.trainable, gradients, strict=True):
            used.append(gradient is not None)
            if gradient is not None:
                out[start:end] = gradient.reshape(-1)
        with torch.no_grad():
            log_ratio = terms.log_probability - terms.old_log
            drift = (((torch.exp(log_ratio) - 1.0) - log_ratio) * terms.sampled).sum()
            clipped = (
                (torch.abs(terms.ratio - 1.0) > config.ppo_clip).float() * terms.sampled
            ).sum()
        return {
            "count": count,
            "used": used,
            "loss": float(loss.detach()),
            "policy": float(terms.policy.detach()) * count,
            "value": float(terms.value.detach()) * count,
            "entropy": float(terms.entropy.detach()) * count,
            "transition": float(terms.predicted.detach()) * terms.rows if terms.rows else 0.0,
            "rows": terms.rows,
            # With nothing asked the term is not a number worth adding up.
            "hidden": float(terms.hidden.detach()) * asked if asked else 0.0,
            "guessed": terms.guessed,
            "kl": float(drift),
            "clip": float(clipped),
            "sampled": float(terms.sampled.sum()),
        }


def combine(
    model: torch.nn.Module,
    gradient: torch.Tensor,
    replies: Sequence[dict[str, Any]],
) -> None:
    """Hand the summed ``gradient`` to the parameters the minibatch reached.

    A parameter no shard reached keeps no gradient, so that the optimizer
    leaves it alone as it does after an ordinary backward pass.
    """
    used: list[bool] | None = None
    for reply in replies:
        if reply["count"]:
            used = (
                reply["used"]
                if used is None
                else [a or b for a, b in zip(used, reply["used"], strict=True)]
            )
    offset, position = 0, 0
    for parameter in model.parameters():
        size = parameter.numel()
        if parameter.requires_grad:
            reached = used is not None and used[position]
            parameter.grad = (
                gradient[offset : offset + size].view(parameter.shape)
                if reached
                else None
            )
            position += 1
        offset += size


def _serve(index, connection, jobs, flat, gradients, setup) -> None:
    """One process: plays the games it draws, then answers for its shard."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        torch.set_num_threads(1)
        rollout._worker_init(
            setup["data_path"],
            setup["base_match_config"],
            setup["max_steps"],
            setup["history_limit"],
            1,
            setup["card_hash_dim"],
        )
        catalog = rollout._WORKER_CATALOG
        model, _ = load_checkpoint(setup["architecture"], catalog, device="cpu")
        bind_parameters(model, flat)
        tensorizer = Tensorizer(catalog, model.config)
        config: TrainConfig = setup["config"]
        shard = Shard(model, config, index=index)

        def policy(spec, seed):
            # A model seat with no checkpoint plays the parameters being trained.
            if spec.get("kind") == "model" and "checkpoint" not in spec:
                return rollout.model_policy(model, tensorizer, spec, seed)
            return rollout._policy(spec, seed)

        def collect(payload):
            # The parameters were changed by another process since last time.
            drop_caches(model)
            shard.load([])
            annotated, kept, failures = [], [], []
            games = excluded = 0
            # Per kind of opponent: games finished, and won by a trained seat.
            outcomes: dict[str, list[int]] = {}
            began = time.monotonic()
            while (item := jobs.get()) is not None:
                number, job = item
                episode = rollout._worker_play(job, policy)
                games += 1
                if episode.get("error"):
                    failures.append((number, episode))
                    continue
                seats = {s for s, spec in enumerate(job.policies) if spec.get("train")}
                episode.update(**payload["annotations"], training_seats=sorted(seats))
                excluded += has_excluded_cards(episode, job.excluded_cards)
                annotated.append((episode, seats))
                if not episode["truncated"] and len(seats) == 1:
                    other = job.policies[1 - min(seats)]
                    kind = "league" if other.get("kind") == "model" else "heuristic"
                    tally = outcomes.setdefault(kind, [0, 0])
                    tally[0] += 1
                    tally[1] += episode["rewards"][min(seats)] > 0
                if number < payload["keep"]:
                    kept.append((number, _for_disk(episode)))
            played = time.monotonic()
            # The model that played is this very object, so a sample shows
            # whether it still answers as it did while playing.
            experiences = build_ppo_experiences(
                annotated,
                model,
                tensorizer,
                config,
                device="cpu",
                verify=setup["verify"],
            )
            return {
                "seconds": (played - began, time.monotonic() - played),
                "games": games,
                "excluded": excluded,
                "outcomes": outcomes,
                "failures": failures,
                "kept": kept,
                "scalars": shard.load(experiences),
            }

        handlers = {
            "collect": collect,
            "normalise": lambda payload: shard.normalise(*payload),
            "plan": lambda payload: shard.plan(*payload),
            "step": lambda payload: shard.gradient(*payload, gradients[index]),
        }
        connection.send(("ready", None))
        while True:
            command, payload = connection.recv()
            if command == "close":
                return
            try:
                connection.send(("done", handlers[command](payload)))
            except Exception:
                connection.send(("error", traceback.format_exc()))
    except (EOFError, KeyboardInterrupt):
        return
    except Exception:
        connection.send(("error", traceback.format_exc()))


class TrainingPool:
    """Processes that play with the model being trained and train it."""

    def __init__(
        self,
        data_path: str | Path,
        base_match_config: dict[str, Any],
        model: torch.nn.Module,
        config: TrainConfig,
        architecture: str | Path,
        *,
        workers: int,
        max_steps: int = 1000,
        history_limit: int | None = 96,
        card_hash_dim: int = 256,
        failure_dir: str | Path | None = None,
        max_failures: int = 0,
        verify: int | None = 64,
    ) -> None:
        """``architecture`` is a checkpoint of ``model``; only its shape is used.

        Each process checks ``verify`` of its recorded actions per batch
        against the model before learning from them; ``None`` checks all.
        """
        if workers < 1:
            raise ValueError("workers must be positive")
        if config.ppo_bc_coefficient > 0 or config.reference_kl_coefficient > 0:
            raise ValueError(
                "pooled training has no imitation labels and no reference policy"
            )
        if next(model.parameters()).device.type != "cpu":
            raise ValueError("pooled training computes on the CPU")
        self.model = model
        self.config = config
        self.failure_dir = Path(failure_dir) if failure_dir else None
        self.max_failures = max_failures
        self.failures = 0
        self.flat = share_parameters(model)
        self.gradients = torch.zeros(workers, self.flat.numel()).share_memory_()
        self.gradient = torch.zeros(self.flat.numel())
        self.scalars: dict[str, list[float]] | None = None
        self.seconds: dict[str, float] = {}
        context = torch.multiprocessing.get_context("spawn")
        self.jobs = context.Queue()
        setup = {
            "data_path": str(data_path),
            "base_match_config": base_match_config,
            "max_steps": max_steps,
            "history_limit": history_limit,
            "card_hash_dim": card_hash_dim,
            "architecture": str(architecture),
            "config": config,
            "verify": verify,
        }
        self.processes, self.connections = [], []
        for index in range(workers):
            ours, theirs = context.Pipe()
            process = context.Process(
                target=_serve,
                args=(index, theirs, self.jobs, self.flat, self.gradients, setup),
                daemon=True,
            )
            process.start()
            theirs.close()
            self.processes.append(process)
            self.connections.append(ours)
        for index in range(workers):
            self._receive(index)

    def _receive(self, index: int) -> Any:
        connection = self.connections[index]
        try:
            while not connection.poll(1.0):
                if not self.processes[index].is_alive():
                    raise RuntimeError(f"training process {index} died")
            kind, value = connection.recv()
        except EOFError as error:
            raise RuntimeError(f"training process {index} died") from error
        if kind == "error":
            raise RuntimeError(f"training process {index} failed:\n{value}")
        return value

    def _call(self, command: str, payload: Any = None) -> list[Any]:
        for connection in self.connections:
            connection.send((command, payload))
        return [self._receive(index) for index in range(len(self.connections))]

    def collect(
        self,
        jobs: Sequence[RolloutJob],
        *,
        keep: int | None = None,
        annotations: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Play ``jobs`` with the current parameters and hold the experiences.

        A model seat whose spec names no checkpoint plays those parameters.
        The first ``keep`` games come back whole, in job order; of the rest
        only the counts do.
        """
        for item in enumerate(jobs):
            self.jobs.put(item)
        for _ in self.connections:
            self.jobs.put(None)
        replies = self._call(
            "collect",
            {
                "keep": len(jobs) if keep is None else keep,
                "annotations": annotations or {},
            },
        )
        for number, episode in sorted(
            (failure for reply in replies for failure in reply["failures"]),
            key=lambda failure: failure[0],
        ):
            self.failures += 1
            if self.failure_dir is not None:
                self.failure_dir.mkdir(parents=True, exist_ok=True)
                path = self.failure_dir / f"failure-{episode['seed']}-{number:06d}.json"
                path.write_text(json.dumps(episode, indent=2), encoding="utf-8")
            if self.failures > self.max_failures:
                raise RuntimeError(
                    f"rollout failure threshold exceeded: {self.failures}; "
                    f"reproduction under {self.failure_dir}"
                )
        if sum(reply["games"] for reply in replies) != len(jobs):
            raise RuntimeError("the training processes lost a game")
        self.scalars = {
            key: [value for reply in replies for value in reply["scalars"][key]]
            for key in ("advantage", "sampled", "return_value", "old_value")
        }
        kept = sorted(
            (item for reply in replies for item in reply["kept"]),
            key=lambda item: item[0],
        )
        return {
            # The slowest process sets the pace: its time playing, then its
            # time turning the games into experiences.
            "seconds": {
                "play": max(reply["seconds"][0] for reply in replies),
                "build": max(reply["seconds"][1] for reply in replies),
            },
            "games": len(jobs),
            "failed": sum(len(reply["failures"]) for reply in replies),
            "excluded": sum(reply["excluded"] for reply in replies),
            "outcomes": {
                kind: {
                    "games": sum(r["outcomes"].get(kind, [0, 0])[0] for r in replies),
                    "wins": sum(r["outcomes"].get(kind, [0, 0])[1] for r in replies),
                }
                for kind in sorted({k for r in replies for k in r["outcomes"]})
            },
            "experiences": len(self.scalars["advantage"]),
            "kept": [episode for _, episode in kept],
        }

    def train(
        self,
        optimizer: torch.optim.Optimizer,
        *,
        rng: random.Random,
        target_kl: float = 0.03,
    ) -> PPOMetrics:
        """PPO epochs over what the last ``collect`` left with the processes."""
        scalars = self.scalars
        if not scalars or not scalars["advantage"]:
            raise ValueError("PPO update needs at least one experience")
        config = self.config
        count = len(scalars["advantage"])
        # Only sampled actions enter the policy gradient, so only they set its scale.
        advantages = torch.tensor(
            [
                value
                for value, sampled in zip(
                    scalars["advantage"], scalars["sampled"], strict=True
                )
                if sampled
            ]
            or [0.0],
            dtype=torch.float32,
        )
        self._call(
            "normalise",
            (float(advantages.mean()), float(advantages.std(unbiased=False))),
        )
        targets = torch.tensor(scalars["return_value"])
        behavior_values = torch.tensor(scalars["old_value"])
        target_variance = float(targets.var(unbiased=False))
        explained_variance = (
            1.0
            - float((targets - behavior_values).var(unbiased=False)) / target_variance
            if target_variance > 1e-12
            else None
        )
        totals = dict.fromkeys(
            ("loss", "policy", "value", "entropy", "kl", "clip", "transition", "hidden"),
            0.0,
        )
        guessed = {"places": 0, "correct": 0, "other": 0}
        transition_count = updates = optimizer_samples = 0
        gradient_norm_sum = 0.0
        steps = math.ceil(count / config.batch_size)
        stop = False
        # Time waiting for the shares, and time adding them up and stepping.
        self.seconds = {"shares": 0.0, "combine": 0.0}
        for _ in range(config.ppo_epochs):
            plans = self._call("plan", (rng.getrandbits(48), steps))
            for step in range(steps):
                total = sum(plan[step][0] for plan in plans)
                places = sum(plan[step][1] for plan in plans)
                if not total:
                    continue
                began = time.monotonic()
                replies = [
                    reply
                    for reply in self._call("step", (step, total, places))
                    if reply["count"]
                ]
                shared = time.monotonic()
                self.seconds["shares"] += shared - began
                torch.sum(self.gradients, dim=0, out=self.gradient)
                combine(self.model, self.gradient, replies)
                gradient_norm = torch.nn.utils.clip_grad_norm_(
                    self.model.parameters(), config.grad_clip
                )
                optimizer.step()
                self.seconds["combine"] += time.monotonic() - shared
                gradient_norm_sum += float(gradient_norm)
                optimizer_samples += total
                rows = sum(reply["rows"] for reply in replies)
                asked = sum(reply["guessed"]["places"] for reply in replies)
                sampled = max(sum(reply["sampled"] for reply in replies), 1.0)
                approximate_kl = sum(reply["kl"] for reply in replies) / sampled
                totals["loss"] += sum(reply["loss"] for reply in replies)
                for key in ("policy", "value", "entropy"):
                    totals[key] += sum(reply[key] for reply in replies) / total
                totals["transition"] += sum(
                    reply["transition"] for reply in replies
                ) / max(rows, 1)
                totals["hidden"] += sum(reply["hidden"] for reply in replies) / max(
                    asked, 1
                )
                totals["kl"] += approximate_kl
                totals["clip"] += sum(reply["clip"] for reply in replies) / sampled
                transition_count += rows
                for key in guessed:
                    guessed[key] += sum(reply["guessed"][key] for reply in replies)
                updates += 1
                if approximate_kl > target_kl:
                    stop = True
                    break
            if stop:
                break
        # The gradients were views of a buffer the next step overwrites.
        optimizer.zero_grad(set_to_none=True)
        denominator = max(updates, 1)
        return PPOMetrics(
            loss=totals["loss"] / denominator,
            policy_loss=totals["policy"] / denominator,
            value_loss=totals["value"] / denominator,
            entropy=totals["entropy"] / denominator,
            approximate_kl=totals["kl"] / denominator,
            clip_fraction=totals["clip"] / denominator,
            reference_kl=0.0,
            updates=updates,
            transition_loss=totals["transition"] / denominator,
            transition_samples=transition_count,
            hidden_loss=totals["hidden"] / denominator,
            hidden_places=guessed["places"],
            hidden_accuracy=guessed["correct"] / max(guessed["places"], 1),
            hidden_unlisted=guessed["other"] / max(guessed["places"], 1),
            collected_experiences=count,
            update_experiences=count,
            optimizer_samples=optimizer_samples,
            unique_optimizer_samples=min(optimizer_samples, count),
            early_stopped=stop,
            mean_gradient_norm=gradient_norm_sum / denominator,
            behavior_value_explained_variance=explained_variance,
        )

    def close(self) -> None:
        for connection, process in zip(self.connections, self.processes, strict=True):
            try:
                if process.is_alive():
                    connection.send(("close", None))
            except (BrokenPipeError, OSError):
                pass
        for process in self.processes:
            process.join(timeout=10)
            if process.is_alive():
                process.terminate()
        self.jobs.close()
