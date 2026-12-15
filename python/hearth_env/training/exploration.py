"""Learned, reward-free sampling for the combination experiment.

Only public facts enter the dynamics inputs. Neither disagreement nor distance
is a target for the playing policy. State sketches are fixed to prevent a
collapsed representation from trivially minimizing the prediction loss.
"""

from __future__ import annotations

from collections import Counter
from functools import lru_cache
from hashlib import blake2b
from math import asinh

import torch
from torch import nn
from torch.nn import functional as F

STATE = 192
ACTION = 64
HORIZON = 4


@lru_cache(maxsize=65536)
def _hash(token):
    return int.from_bytes(blake2b(token.encode(), digest_size=8).digest(), "little")


def _add(vector, token, value=1.0):
    h = _hash(token)
    vector[(h >> 1) % len(vector)] += value if h & 1 else -value


def _fields(v, scope, record):
    for field, value in record.items():
        if isinstance(value, (float, int)) and value:
            _add(v, f"{scope}/{field}", asinh(value))


def public_actions(d):
    """Collapse redundant placements only in the dynamics probe."""
    return [a for a in d["actions"] if a["kind"] not in ("concede", "play_card_at")]


class Sketch:
    """Shared Lua/card features plus a signed projection of the public state."""

    def __init__(self, catalog):
        self.catalog = catalog
        self.cards = {}

    def card(self, name):
        if name not in self.cards:
            # Fold the existing semantic features into one small action vector.
            v = [0.0] * ACTION
            for i, value in enumerate(self.catalog.feature(name)):
                v[i % ACTION] += value
            _add(v, f"face/{name}")
            self.cards[name] = v
        return self.cards[name]

    @staticmethod
    def faces(d):
        return {e["entity"]: e["card_id"] for e in d["observation"]["entities"]}

    def action(self, faces, action):
        v = [0.0] * ACTION
        _add(v, action["kind"])
        _fields(
            v,
            "action",
            {k: action.get(k) for k in ("mana_cost", "board_position", "choice_index")},
        )
        for ref in action["sources"]:
            if ref in faces:
                for j, x in enumerate(self.card(faces[ref])):
                    v[j] += x
        for role, name in (
            ("target", faces.get(action["target"])),
            ("semantic", action.get("semantic_card_id")),
        ):
            if name:
                _add(v, f"{role}/{name}")
        return torch.tensor(v, dtype=torch.float32)

    def state(self, d):
        # No reference numbers, deck order, hidden identities, seed, timestamps
        # or command log. Swapping the order of identical actions is not new.
        o = d["observation"]
        v = [0.0] * STATE
        for side in ("self_player", "opponent"):
            p = o[side]
            _fields(
                v,
                side,
                {
                    k: x
                    for k, x in p.items()
                    if k not in ("hero", "weapon", "hero_power")
                },
            )
            _fields(v, side + "/counters", p.get("public_counters", {}))
            for group, items in p.get("history", {}).items():
                if isinstance(items, list):
                    _add(v, side + "/" + group, asinh(len(items)))
        faces = self.faces(d)
        for e in o["entities"]:
            key = f"{e['controller']}/{e['area']}/{e['card_id']}"
            _add(v, key)
            _fields(
                v, key, {k: x for k, x in e.items() if k not in ("position", "entity")}
            )
            _fields(v, key, e.get("public_counters", {}))
            for word in e["keywords"]:
                _add(v, key + "/" + word)
        for a in public_actions(d):
            src = tuple(faces.get(i) for i in a["sources"])
            _add(
                v,
                str(
                    (
                        a["kind"],
                        src,
                        faces.get(a["target"]),
                        a.get("semantic_card_id"),
                        a.get("choice_index"),
                    )
                ),
            )
        return torch.tensor(v, dtype=torch.float32).asinh()


class Dynamics(nn.Module):
    """Independent bootstrapped multi-step predictors of public state changes."""

    def __init__(self, count=3):
        super().__init__()
        self.members = nn.ModuleList(
            [
                nn.Sequential(
                    nn.Linear(STATE + ACTION * HORIZON, 128),
                    nn.SiLU(),
                    nn.Linear(128, 64),
                    nn.SiLU(),
                    nn.Linear(64, STATE),
                )
                for _ in range(count)
            ]
        )

    def forward(self, x):
        return torch.stack([m(x) for m in self.members])

    def loss(self, x, delta):
        y = self(x)
        rows = torch.randint(len(x), (len(self.members), len(x)))
        return F.smooth_l1_loss(
            y[torch.arange(len(self.members))[:, None], rows], delta[rows]
        )

    @staticmethod
    def inputs(states, actions):
        return torch.cat((states, F.pad(actions, (0, ACTION * (HORIZON - 1)))), dim=-1)

    @torch.no_grad()
    def uncertainty(self, state, actions):
        x = self.inputs(state.expand(len(actions), -1), actions)
        return self(x).var(0, unbiased=False).mean(-1).tolist()

    @torch.no_grad()
    def embed(self, states):
        # Shared features of predictors fitted on action-conditional futures.
        x = self.inputs(states, states.new_zeros((len(states), ACTION)))
        return F.normalize(torch.cat([m[:-1](x) for m in self.members], -1), dim=-1)


def transitions(history, state, action, after):
    """All suffixes up to HORIZON. Never cross an intervention or a seat change."""
    trail = (*history, (state, action))[-HORIZON:]
    for j, (start, _) in enumerate(trail):
        acts = torch.cat([a for _, a in trail[j:]])
        yield (
            F.pad(torch.cat((start, acts)), (0, ACTION * HORIZON - len(acts))),
            after - start,
        )


def diverse_indices(z, memory, limit, rng):
    """Farthest-first coverage, with a uniformly random starting point on cold start."""
    if not len(z) or not limit:
        return []
    if memory is None or not len(memory):
        distance = z.new_zeros(len(z))
        distance[rng.randrange(len(z))] = 1
    else:
        distance = torch.cdist(z, memory).amin(-1)
    selected = []
    for _ in range(min(limit, len(z))):
        i = int(distance.argmax())
        selected.append(i)
        d = (z - z[i]).norm(dim=1)
        distance = (
            d if memory is None and len(selected) == 1 else torch.minimum(distance, d)
        )
        distance[selected] = -1
    return selected


def offer_groups(d, deck, rng, preferred=()):
    """Open the full remaining pool in overlapping experiments with a real hand cap.

    Called only immediately after the opening mulligans. The Coin and generated
    cards stay in hand. A missing or transformed starting card is never invented.
    """
    o = d["observation"]
    hand = o["self_player"]["hand"]
    capacity = 10 - len(hand)
    if capacity <= 0:
        return []
    faces = Sketch.faces(d)
    remaining = Counter(deck) - Counter(faces[i] for i in hand)
    cards = list(remaining.elements())
    rng.shuffle(cards)
    front = []
    for name in preferred:
        if name in cards:
            cards.remove(name)
            front.append(name)
    order = front + cards
    return [order[i : i + capacity] for i in range(0, len(order), capacity)]
