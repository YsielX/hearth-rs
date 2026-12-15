"""Offline policy variants. The game engine and production checkpoint schema are unchanged."""

from __future__ import annotations

import copy
import hashlib

import torch
from hearth_env.training.checkpoint import load_checkpoint
from torch import nn


class SplitPolicy(nn.Module):
    """Train scorers separately and predict their mixture from the public state."""

    def __init__(self, scorer, hidden):
        super().__init__()
        self.normal = scorer
        self.special = copy.deepcopy(scorer)
        # HearthQNetwork._action_features repeats the same context at the start
        # of each action. Reading the first row avoids any dependence on padding.
        self.width = hidden * 2
        self.gate = nn.Sequential(
            nn.Linear(self.width, 64), nn.GELU(), nn.Linear(64, 1)
        )
        self.teacher = None
        self.features = None
        self.force = None
        self.mixing = "soft"
        self.last_gate = None

    def forward(self, x):
        state = x[:, 0, : self.width].detach()
        normal, special = self.normal(x), self.special(x)
        if self.teacher is not None:
            if not torch.is_grad_enabled() or self.teacher.shape != state.shape[:1]:
                raise ValueError(
                    "training-only assignment used outside supervised batch"
                )
            self.features = state
            return torch.where(self.teacher[:, None, None], special, normal)
        prob = self.gate(state).sigmoid()
        self.last_gate = prob.detach()
        if self.force is not None:
            return special if self.force else normal
        if self.mixing == "hard":
            return torch.where(prob.unsqueeze(1) >= 0.5, special, normal)
        if self.mixing == "equal":
            return torch.lerp(normal, special, 0.5)
        if self.mixing != "soft":
            raise ValueError(self.mixing)
        return torch.lerp(normal, special, prob.unsqueeze(1))


class ResidualPolicy(nn.Module):
    """A correction for each legal action. The initial residual is identically zero."""

    def __init__(self, scorer):
        super().__init__()
        self.base = scorer.requires_grad_(False)
        self.delta = copy.deepcopy(scorer).requires_grad_(True)
        nn.init.zeros_(self.delta[-1].weight)
        nn.init.zeros_(self.delta[-1].bias)

    def forward(self, x):
        return self.base(x) + self.delta(x)


def install(model, kind):
    if kind == "split":
        model.action_scorer = SplitPolicy(model.action_scorer, model.config.hidden_dim)
    elif kind == "residual":
        model.requires_grad_(False)
        model.action_scorer = ResidualPolicy(model.action_scorer)
    else:
        raise ValueError(kind)
    return model.eval()


def load_actor(path, catalog):
    if path.name != "heads.pt":
        model, _ = load_checkpoint(path, catalog, strict_pack=True)
        return model.eval()
    payload = torch.load(path, map_location="cpu", weights_only=True)
    base = path.parent.parent / "base.pt"
    if hashlib.sha256(base.read_bytes()).hexdigest() != payload["anchor"]:
        raise ValueError("wrong base for experimental policy")
    model, _ = load_checkpoint(base, catalog, strict_pack=True)
    install(model, payload["variant"])
    model.load_state_dict(payload["state"], strict=True)
    return model.eval()
