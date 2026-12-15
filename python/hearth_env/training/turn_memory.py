"""All visible turn decisions in order, alongside the detailed short history."""

import math

import torch
from torch import nn

# Only events already redacted for the viewer. Never copy a command from
# the other seat: that would expose private choices and unrevealed Secrets.
# Stable checkpoint vocabulary. Append new public kinds, never reorder.
ACTIONS = (
    "turn_started",
    "card_played",
    "spell_targeted",
    "minion_played",
    "weapon_played",
    "location_played",
    "card_traded",
    "location_used",
    "hero_power_used",
    "attack",
    "choice_requested",
    "choice_made",
    "secret_played",
    "secret_revealed",
    "turn_ended",
    "spell_cast",
    "card_countered",
    "magnetized",
    "hero_power_replaced",
    "hero_replaced",
)
KINDS = {name: i + 1 for i, name in enumerate(ACTIONS)}


def encode_trace(obs, catalog):
    history = obs["history"]
    if history.get("has_earlier_events"):
        raise ValueError(
            "turn memory requires an untruncated public stream (history_limit=None)"
        )
    kinds, faces, numbers = [], [], []
    owner = 0
    for rec in history["events"]:
        ev = rec["event"]
        name = ev["kind"]
        if name not in KINDS:
            continue
        side = {"self_player": 1, "opponent": -1}.get(ev.get("player"), 0)
        if name == "turn_started":
            owner = side
        kinds.append(KINDS[name])
        entities = ev.get("entities", [])
        faces.append(([catalog.index(e["card_id"]) for e in entities[:2]] + [0, 0])[:2])
        numbers.append(
            [
                side or owner,
                rec["turn"] / 40,
                (obs["turn"] - rec["turn"]) / 20,
                ev.get("cost", 0) / 10,
                ev.get("position", -1) / 7,
                ev.get("choice_index", -1) / 10,
            ]
        )
    return {
        "trace_kinds": torch.tensor(kinds or [0], dtype=torch.long),
        "trace_cards": torch.tensor(faces or [[0, 0]], dtype=torch.long),
        "trace_numeric": torch.tensor(numbers or [[0.0] * 6], dtype=torch.float32),
    }


class TurnMemory(nn.Module):
    """Shared temporal encoder with a context query, no learned length cap."""

    def __init__(self, hidden, heads):
        super().__init__()
        self.kind = nn.Embedding(1 + len(KINDS), hidden, padding_idx=0)
        self.inputs = nn.Linear(2 * hidden + 6, hidden)
        self.encoder = nn.TransformerEncoderLayer(
            hidden, heads, hidden * 2, dropout=0.0, batch_first=True
        )
        self.query = nn.Linear(2 * hidden, hidden)
        self.out = nn.Linear(hidden, 2 * hidden, bias=False)
        nn.init.zeros_(self.out.weight)

    def forward(self, batch, cards, context):
        codes = batch["trace_kinds"]
        x = self.kind(codes) + self.inputs(
            torch.cat((cards.flatten(2), batch["trace_numeric"]), -1)
        )
        _, length, dim = x.shape
        times = torch.arange(length, device=x.device)[:, None]
        freq = torch.exp(
            -math.log(10000) * torch.arange(0, dim, 2, device=x.device) / dim
        )
        pos = times * freq
        x = x + torch.cat((pos.sin(), pos.cos()), dim=-1)[:, :dim].to(x.dtype)
        mask = codes.eq(0)
        # An empty pre-mulligan trace has a dummy key, then zero contribution.
        mask[:, 0] = False
        x = self.encoder(x, src_key_padding_mask=mask)
        logits = (self.query(context)[:, None] * x).sum(-1) / math.sqrt(dim)
        weights = logits.masked_fill(mask, -torch.inf).softmax(1)
        return self.out((x * weights.unsqueeze(-1)).sum(1)) * codes[:, :1].ne(0)
