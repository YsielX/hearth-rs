from __future__ import annotations

from dataclasses import replace

import torch
from torch import nn

from .catalog import CardCatalog
from .config import ModelConfig
from .semantic_model import SemanticEncoder
from .tensorize import ACTION_KINDS


class HearthQNetwork(SemanticEncoder, nn.Module):
    """One shared state encoder followed by a score for every legal action."""

    def __init__(self, catalog: CardCatalog, config: ModelConfig) -> None:
        super().__init__()
        if config.architecture_version not in {1, 2, 3}:
            raise ValueError("unsupported model architecture version")
        if config.architecture_version >= 3:
            self._init_semantic(catalog, config)
            if config.sequence_head:
                self.enable_sequence_head()
            if config.turn_horizon:
                self.enable_turn_memory(config.turn_horizon)
            return
        self.config = config
        hidden = config.hidden_dim
        features = torch.tensor(catalog.feature_matrix(), dtype=torch.float32)
        self.register_buffer("card_feature_table", features, persistent=False)
        self.card_id_embedding = nn.Embedding(
            len(catalog.card_ids), hidden, padding_idx=0
        )
        self.card_semantic = nn.Sequential(
            nn.Linear(catalog.feature_dim, hidden), nn.GELU(), nn.LayerNorm(hidden)
        )
        self.entity_state = nn.Sequential(
            nn.Linear(config.entity_state_dim, hidden), nn.GELU()
        )
        layer = nn.TransformerEncoderLayer(
            hidden,
            config.attention_heads,
            hidden * 4,
            config.dropout,
            batch_first=True,
            norm_first=True,
        )
        self.entity_encoder = nn.TransformerEncoder(
            layer, config.transformer_layers, enable_nested_tensor=False
        )
        self.history_kind = nn.Embedding(256, hidden)
        self.history_numeric = nn.Linear(config.history_numeric_dim, hidden)
        history_layer = nn.TransformerEncoderLayer(
            hidden,
            config.attention_heads,
            hidden * 4,
            config.dropout,
            batch_first=True,
            norm_first=True,
        )
        self.history_encoder = nn.TransformerEncoder(
            history_layer, 1, enable_nested_tensor=False
        )
        self.global_encoder = nn.Sequential(
            nn.Linear(config.global_dim, hidden), nn.GELU(), nn.LayerNorm(hidden)
        )
        self.context = nn.Sequential(
            nn.Linear(hidden * 4, hidden * 2),
            nn.GELU(),
            nn.LayerNorm(hidden * 2),
        )
        self.action_kind = nn.Embedding(len(ACTION_KINDS), hidden)
        self.action_numeric = nn.Linear(config.action_numeric_dim, hidden)
        self.action_scorer = nn.Sequential(
            nn.Linear(hidden * 7, hidden * 2),
            nn.GELU(),
            nn.Dropout(config.dropout),
            nn.Linear(hidden * 2, hidden),
            nn.GELU(),
            nn.Linear(hidden, 1),
        )
        self.value_head = nn.Sequential(
            nn.Linear(hidden * 2, hidden),
            nn.GELU(),
            nn.Linear(hidden, 1),
        )
        # A BC checkpoint has no value target. Starting at zero is a stable,
        # honest prior when such a checkpoint is promoted into PPO training.
        nn.init.zeros_(self.value_head[-1].weight)
        nn.init.zeros_(self.value_head[-1].bias)

    def enable_sequence_head(self) -> None:
        """Extend a CPU study model before constructing its optimizer."""
        if hasattr(self, "sequence_head"):
            return
        self.config = replace(self.config, sequence_head=True)
        hidden = self.config.hidden_dim
        self.sequence_head = nn.Sequential(
            nn.Linear(self.action_scorer[0].in_features, hidden),
            nn.GELU(),
            nn.Linear(hidden, 1),
            nn.Tanh(),
        )

    def enable_turn_memory(self, horizon: int) -> None:
        """Extend a semantic actor on CPU, retaining every existing weight."""
        from .turn_memory import TurnMemory

        if horizon < 1 or hasattr(self, "turn_memory"):
            raise ValueError("expected a new turn memory and positive horizon")
        self.config = replace(self.config, turn_horizon=horizon)
        hidden = self.config.hidden_dim
        self.turn_memory = TurnMemory(hidden, self.config.attention_heads)
        # Two pass-one-side experiments, then the actual self-play outcome.
        self.clocks = nn.ModuleList([
            nn.Sequential(nn.Linear(2 * hidden, hidden), nn.GELU(), nn.Linear(hidden, size))
            for size in (horizon + 1, horizon + 1, 2 * horizon + 1)
        ])

    def encode_card(self, indices: torch.Tensor) -> torch.Tensor:
        if self.config.architecture_version >= 3:
            table = getattr(self, "_forward_card_table", None)
            if table is None:
                table = self._semantic_card_table()
            return table[indices]
        safe = indices.clamp(0, self.card_feature_table.shape[0] - 1)
        semantic = self.card_semantic(self.card_feature_table[safe])
        return semantic + self.card_id_embedding(safe)

    @staticmethod
    def _masked_mean(values: torch.Tensor, mask: torch.Tensor) -> torch.Tensor:
        weights = mask.to(values.dtype).unsqueeze(-1)
        return (values * weights).sum(dim=1) / weights.sum(dim=1).clamp_min(1.0)

    def _encode_state(
        self, batch: dict[str, torch.Tensor]
    ) -> tuple[torch.Tensor, torch.Tensor]:
        if self.config.architecture_version >= 3:
            return self._encode_semantic_state(batch)
        public_card_values = self.encode_card(batch["entity_public_cards"])
        public_card_weights = (
            batch["entity_public_card_mask"].to(public_card_values.dtype).unsqueeze(-1)
        )
        # Keep multiplicity: two identical Starship pieces are semantically
        # different from one even though their mean embedding is identical.
        public_card_context = (public_card_values * public_card_weights).sum(2)
        entity = (
            self.encode_card(batch["entity_cards"])
            + self.entity_state(batch["entity_state"])
            + public_card_context
        )
        entity = self.entity_encoder(entity, src_key_padding_mask=~batch["entity_mask"])
        entity_context = self._masked_mean(entity, batch["entity_mask"])

        history_card_values = self.encode_card(batch["history_cards"])
        history_card_weights = (
            batch["history_card_mask"].to(history_card_values.dtype).unsqueeze(-1)
        )
        history_card_context = (history_card_values * history_card_weights).sum(
            2
        ) / history_card_weights.sum(2).clamp_min(1)
        history = (
            self.history_kind(batch["history_kinds"])
            + history_card_context
            + self.history_numeric(batch["history_numeric"])
        )
        history = self.history_encoder(
            history, src_key_padding_mask=~batch["history_mask"]
        )
        history_context = self._masked_mean(history, batch["history_mask"])
        deck_context = self._masked_mean(
            self.encode_card(batch["deck_cards"]), batch["deck_mask"]
        )
        global_context = self.global_encoder(batch["global_state"])
        context = self.context(
            torch.cat(
                [global_context, entity_context, history_context, deck_context], dim=-1
            )
        )
        return entity, context

    def action_features(
        self, batch: dict[str, torch.Tensor]
    ) -> tuple[torch.Tensor, torch.Tensor]:
        """Return differentiable public action features and state context."""

        action, context, _ = self._action_features(batch)
        return action, context

    def _action_features(
        self, batch: dict[str, torch.Tensor]
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        entity, context = self._encode_state(batch)

        _, action_count, _ = batch["action_sources"].shape
        safe_sources = batch["action_sources"].clamp_min(0)
        expanded_entities = entity.unsqueeze(1).expand(-1, action_count, -1, -1)
        source_values = torch.gather(
            expanded_entities,
            2,
            safe_sources.unsqueeze(-1).expand(-1, -1, -1, entity.shape[-1]),
        )
        source_weights = batch["action_source_mask"].to(entity.dtype).unsqueeze(-1)
        source_context = (source_values * source_weights).sum(2) / source_weights.sum(
            2
        ).clamp_min(1)

        safe_targets = batch["action_targets"].clamp_min(0)
        target_context = torch.gather(
            entity,
            1,
            safe_targets.unsqueeze(-1).expand(-1, -1, entity.shape[-1]),
        )
        has_target = batch["action_targets"].ge(0).unsqueeze(-1)
        target_context = target_context * has_target

        action_card_values = self.encode_card(batch["action_semantic_cards"])
        action_card_weights = (
            batch["action_semantic_card_mask"]
            .to(action_card_values.dtype)
            .unsqueeze(-1)
        )
        action_card_context = (action_card_values * action_card_weights).sum(
            2
        ) / action_card_weights.sum(2).clamp_min(1)
        if self.config.extended_semantics:
            action_card_context = action_card_context + self._choice_text(
                batch["action_text_tokens"], batch["action_text_numbers"])

        parts = [
            context.unsqueeze(1).expand(-1, action_count, -1),
            self.action_kind(batch["action_kinds"]),
            self.action_numeric(batch["action_numeric"]),
            source_context,
            target_context,
            action_card_context,
        ]
        if self.config.structured_semantics:
            # Entities left and right of the slot a minion would be played into.
            neighbors = self._references(entity, batch["action_neighbors"])
            parts.append(self.action_neighbor(neighbors.flatten(2)))
        action = torch.cat(parts, dim=-1)
        if self.config.architecture_version >= 3:
            self._forward_card_table = None
        return action, context, entity

    def _mulligan_logits(
        self,
        batch: dict[str, torch.Tensor],
        entity: torch.Tensor,
        context: torch.Tensor,
        logits: torch.Tensor,
    ) -> torch.Tensor:
        """Score an opening-hand subset as the sum of its cards' replace scores.

        The environment lists every subset of the hand as one action. With
        additive logits, the softmax over all subsets equals an independent
        keep/replace decision per card: P(S) = prod sigmoid(+-s_card). The
        action list, PPO log-probabilities and expert labels are unchanged.
        """
        mulligan = batch["action_kinds"].eq(ACTION_KINDS["mulligan"]) & batch[
            "action_mask"
        ]
        rows = mulligan.any(1)
        if not rows.any():
            return logits
        cards = entity[rows]
        scores = self.mulligan_scorer(
            torch.cat(
                (context[rows].unsqueeze(1).expand(-1, cards.shape[1], -1), cards), -1
            )
        )
        subset = self._references(scores, batch["action_sources"][rows]).squeeze(-1)
        totals = subset.sum(-1).to(logits.dtype)
        logits = logits.clone()
        logits[rows] = torch.where(mulligan[rows], totals, logits[rows])
        return logits

    def policy_value(
        self, batch: dict[str, torch.Tensor]
    ) -> tuple[torch.Tensor, torch.Tensor]:
        """Return masked policy logits and the actor-relative state value."""
        logits, value, _ = self.evaluate(batch)
        return logits, value

    def evaluate(
        self,
        batch: dict[str, torch.Tensor],
        actions: torch.Tensor | None = None,
        faces: bool = False,
        sequence: bool = False,
        clocks: bool = False,
    ) -> tuple[torch.Tensor, torch.Tensor, dict[str, torch.Tensor] | None]:
        """Policy logits, state value and, when asked, auxiliary predictions.

        One pass through the state encoder serves all of them, so they can be
        trained alongside the policy at little extra cost. For ``actions`` the
        third value is the predicted next state. With ``faces`` it is, or also
        holds under ``"faces"``, the guess for each face-down card (hidden.py).
        """
        action, context, entity = self._action_features(batch)
        face_logits = None
        if self.config.architecture_version >= 3:
            face_logits, self._forward_faces = self._forward_faces, None
        if faces and face_logits is None:
            raise ValueError("this model does not guess face-down cards")
        prediction = {"faces": face_logits} if faces else None
        if sequence:
            if not self.config.sequence_head:
                raise ValueError("this model has no sequence head")
            prediction = {**(prediction or {}), "sequence": self.sequence_head(action).squeeze(-1)}
        if clocks:
            if not self.config.turn_horizon:
                raise ValueError("checkpoint has no turn predictors")
            prediction = prediction or {}
            for key, head in zip(("attack_time", "survival_time", "outcome_time"), self.clocks):
                prediction[key] = head(context)
        if actions is not None:
            if not self.config.transition_head:
                raise ValueError("this model has no transition head")
            rows = torch.arange(action.shape[0], device=action.device)
            prediction = {
                **(prediction or {}),
                **self.transition_head(
                    entity,
                    batch["entity_mask"],
                    context,
                    action[rows, actions],
                    batch["action_sources"][rows, actions],
                    batch["action_targets"][rows, actions],
                ),
            }
        logits = self.action_scorer(action).squeeze(-1)
        if self.config.structured_semantics:
            logits = self._mulligan_logits(batch, entity, context, logits)
        logits = logits.masked_fill(
            ~batch["action_mask"], torch.finfo(logits.dtype).min
        )
        value = torch.tanh(self.value_head(context).squeeze(-1))
        return logits, value, prediction

    def forward(self, batch: dict[str, torch.Tensor]) -> torch.Tensor:
        logits, _ = self.policy_value(batch)
        return logits

    def extra_repr(self) -> str:
        return f"hidden_dim={self.config.hidden_dim}"


def selected_q(q_values: torch.Tensor, actions: torch.Tensor) -> torch.Tensor:
    return q_values.gather(1, actions.unsqueeze(1)).squeeze(1)


def parameter_count(model: nn.Module) -> int:
    return sum(parameter.numel() for parameter in model.parameters())
