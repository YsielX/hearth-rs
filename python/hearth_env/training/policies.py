from __future__ import annotations

import random
import math
from collections.abc import Sequence
from typing import Any, Protocol

import torch

from .model import HearthQNetwork
from .distribution import policy_logits
from .tensorize import Tensorizer, collate, move_batch


class Policy(Protocol):
    def choose(self, decision: dict[str, Any], self_deck: Sequence[str]) -> int: ...


class RandomPolicy:
    def __init__(self, seed: int = 0) -> None:
        self.rng = random.Random(seed)

    def choose(self, decision: dict[str, Any], self_deck: Sequence[str]) -> int:
        return self.rng.choice([action["index"] for action in decision["actions"]])


class HeuristicPolicy:
    """Transport adapter for the Rust bot, bound by the rollout environment.

    With ``epsilon`` the bot sometimes takes a uniformly random legal action
    other than conceding. Data that should cover what every card does, rather
    than what a good player would do with it, is generated this way.
    """

    def __init__(self, epsilon: float = 0.0, seed: int = 0):
        if not 0.0 <= epsilon <= 1.0:
            raise ValueError("epsilon must be between 0 and 1")
        self.env = None
        self.epsilon = epsilon
        self.rng = random.Random(seed)

    def choose(self, decision, self_deck):
        if self.env is None:
            raise RuntimeError("Rust bot must be bound to its rollout environment")
        if self.epsilon and self.rng.random() < self.epsilon:
            return self.rng.choice(
                [a["index"] for a in decision["actions"] if a["kind"] != "concede"]
            )
        return self.env.heuristic_action(decision["id"])


class ModelPolicy:
    def __init__(
        self,
        model: HearthQNetwork,
        tensorizer: Tensorizer,
        *,
        device: str,
        epsilon: float = 0.0,
        seed: int = 0,
        sample: bool = False,
        temperature: float = 1.0,
    ) -> None:
        self.model = model
        self.tensorizer = tensorizer
        self.device = device
        self.epsilon = epsilon
        self.rng = random.Random(seed)
        self.sample = sample
        self.temperature = temperature
        self.last_behavior: dict[str, float] | None = None
        self.last_diagnostics: dict[str, float] = {}
        # With ``keep_encoding`` the tensors each decision was read from are
        # kept, packed, for a learner to train on without rebuilding them.
        self.keep_encoding = False
        self.last_encoding: bytes | None = None

    @torch.no_grad()
    def choose(self, decision: dict[str, Any], self_deck: Sequence[str]) -> int:
        self.last_behavior = None
        self.last_encoding = None
        if self.rng.random() < self.epsilon:
            return self.rng.choice([a["index"] for a in decision["actions"]
                if self.model.config.allow_concede or a["kind"] != "concede"])
        was_training = self.model.training
        self.model.eval()
        encoded = self.tensorizer.encode(decision, self_deck)
        if self.keep_encoding:
            self.last_encoding = self.tensorizer.pack(encoded)
        batch = move_batch(collate([encoded]), self.device)
        logits, state_value = self.model.policy_value(batch)
        values = policy_logits(
            logits,
            batch,
            temperature=self.temperature if self.sample else 1.0,
        )[0]
        probabilities = torch.softmax(values, dim=0)
        count = int(batch["action_policy_mask"][0].sum())
        top = probabilities.topk(min(2, len(probabilities))).values
        self.last_diagnostics = {
            "entropy": float(-(probabilities * probabilities.clamp_min(1e-30).log()).sum()) / max(math.log(max(count, 2)), 1e-8),
            "margin": float(top[0] - top[1]) if len(top) > 1 else 1.0,
            "supported_actions": count,
        }
        if self.sample:
            if self.temperature <= 0:
                raise ValueError("sampling temperature must be positive")
            probabilities = torch.softmax(values, dim=0)
            action = int(
                torch.multinomial(
                    probabilities,
                    1,
                    generator=torch.Generator(device="cpu").manual_seed(
                        self.rng.randrange(2**63)
                    )
                    if probabilities.device.type == "cpu"
                    else None,
                ).item()
            )
            self.last_behavior = {
                "log_probability": float(values.log_softmax(0)[action].item()),
                "value": float(state_value[0].item()),
                "temperature": self.temperature,
                "action_support": "all_legal" if self.model.config.allow_concede else "no_concede",
            }
        else:
            action = int(values.argmax().item())
        if was_training:
            self.model.train()
        return action
