"""Shared effect-language encoder and public-state relational encoder."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import torch
from torch import nn

from .semantics import (
    CLASSES,
    EVENT_KINDS,
    HISTORY_GROUPS,
    KEYWORDS,
    KINDS,
    ROLES,
    STATIC_DIM,
    ZONES,
    effect_tokens,
    keyword_features,
    static_features,
    vocabulary,
)


class EffectTextEncoder(nn.Module):
    """Local effect phrases retain word order and bind numbers to their words."""

    def __init__(self, vocab_size: int, width: int, hidden: int) -> None:
        super().__init__()
        self.words = nn.Embedding(vocab_size, width, padding_idx=0)
        self.numbers = nn.Linear(2, width, bias=False)
        self.phrases = nn.ModuleList(
            nn.Conv1d(width, width, kernel, padding=kernel // 2) for kernel in (1, 3, 5)
        )
        self.output = nn.Sequential(
            nn.Linear(width * 6, hidden), nn.GELU(), nn.LayerNorm(hidden)
        )

    def forward(
        self,
        tokens: torch.Tensor,
        numbers: torch.Tensor,
        extra: torch.Tensor | None = None,
    ) -> torch.Tensor:
        mask = tokens.ne(0)
        words = self.words(tokens) + self.numbers(numbers)
        if extra is not None:
            words = words + extra
        words = words * mask.unsqueeze(-1)
        phrase_outputs = []
        for conv in self.phrases:
            phrase = torch.nn.functional.gelu(conv(words.transpose(1, 2))).transpose(
                1, 2
            )
            mean = (phrase * mask.unsqueeze(-1)).sum(1) / mask.sum(
                1, keepdim=True
            ).clamp_min(1)
            maximum = phrase.masked_fill(
                ~mask.unsqueeze(-1), torch.finfo(phrase.dtype).min
            ).amax(1)
            maximum = torch.where(mask.any(1, keepdim=True), maximum, 0)
            phrase_outputs.extend((mean, maximum))
        return self.output(torch.cat(phrase_outputs, -1))


class SemanticEncoder:
    """Mixin used by HearthQNetwork; legacy parameters stay separately loadable."""

    def _init_semantic(self, catalog: Any, config: Any) -> None:
        from .tensorize import ACTION_KINDS

        self.config = replace(
            config,
            text_vocabulary=config.text_vocabulary or vocabulary(catalog.entries),
        )
        programs = {}
        if config.structured_semantics:
            from .lua_effects import extract_cards
            from .lua_effects import vocabulary as effect_vocabulary

            if [name for name, _ in config.keyword_effects] != list(KEYWORDS):
                raise ValueError(
                    "structured semantics needs every keyword module's program: "
                    "set keyword_effects=lua_effects.keyword_effects(data, KEYWORDS)"
                )
            extracted = extract_cards(catalog.entries)
            programs = {card: program for card, (program, _) in extracted.items()}
            keyword_programs = [
                [(word, (a, b)) for word, a, b in program]
                for _, program in config.keyword_effects
            ]
            self.config = replace(
                self.config,
                effect_vocabulary=config.effect_vocabulary
                or effect_vocabulary([*programs.values(), *keyword_programs]),
            )
        config = self.config
        hidden = config.hidden_dim
        indices = {word: i for i, word in enumerate(config.text_vocabulary)}
        token_table = torch.zeros(
            len(catalog.card_ids), config.max_card_tokens, dtype=torch.long
        )
        number_table = torch.zeros(len(catalog.card_ids), config.max_card_tokens, 2)
        feature_table = torch.zeros(len(catalog.card_ids), STATIC_DIM)
        for i, card in enumerate(catalog.card_ids[2:], 2):
            definition = catalog.entries[card]["definition"]
            tokens = effect_tokens(str(definition.get("text") or ""))
            if len(tokens) > config.max_card_tokens:
                raise ValueError(
                    f"card text exceeds max_card_tokens={config.max_card_tokens}: {card} ({len(tokens)})"
                )
            for j, (word, numbers) in enumerate(tokens):
                token_table[i, j] = indices.get(word, 1)
                number_table[i, j] = torch.tensor(numbers)
            feature_table[i] = torch.tensor(static_features(definition))
        used_tokens = max(int(token_table.ne(0).sum(1).max()), 1)
        token_table = token_table[:, :used_tokens]
        number_table = number_table[:, :used_tokens]
        self.register_buffer("card_feature_table", feature_table, persistent=False)
        self.register_buffer("card_token_table", token_table, persistent=False)
        self.register_buffer("card_number_table", number_table, persistent=False)
        self.card_text = EffectTextEncoder(len(indices), config.text_dim, hidden)
        if config.structured_semantics:
            from .structured_tensorize import DERIVED_DIM, SLOT_COUNT
            from .tensorize import AREAS

            effect_indices = {word: i for i, word in enumerate(config.effect_vocabulary)}
            effect_tokens_table = torch.zeros(
                len(catalog.card_ids), config.max_effect_tokens, dtype=torch.long
            )
            effect_numbers_table = torch.zeros(
                len(catalog.card_ids), config.max_effect_tokens, 2
            )
            # Catalog row of the card a ``<card>`` token names; 0 elsewhere.
            effect_references_table = torch.zeros(
                len(catalog.card_ids), config.max_effect_tokens, dtype=torch.long
            )
            # Programs longer than the capacity keep their leading hooks. Only
            # a few modules exceed it; the count is reported, not hidden.
            self.truncated_effect_programs = 0
            for i, card in enumerate(catalog.card_ids[2:], 2):
                program = programs.get(card, [])
                if len(program) > config.max_effect_tokens:
                    self.truncated_effect_programs += 1
                for j, (word, numbers) in enumerate(program[: config.max_effect_tokens]):
                    effect_tokens_table[i, j] = effect_indices.get(word, 1)
                    effect_numbers_table[i, j] = torch.tensor(numbers)
                for j, referenced in extracted.get(card, ((), ()))[1]:
                    if j < config.max_effect_tokens:
                        effect_references_table[i, j] = catalog.index(referenced)
            # Keyword modules use the same encoder as card modules. A card's
            # printed keywords and an entity's current keywords both select
            # rows of this table, so "has Taunt" carries Taunt's rules.
            keyword_length = max(max(map(len, keyword_programs)), 1)
            keyword_tokens = torch.zeros(len(KEYWORDS), keyword_length, dtype=torch.long)
            keyword_numbers = torch.zeros(len(KEYWORDS), keyword_length, 2)
            for i, program in enumerate(keyword_programs):
                for j, (word, numbers) in enumerate(program):
                    keyword_tokens[i, j] = effect_indices.get(word, 1)
                    keyword_numbers[i, j] = torch.tensor(numbers)
            card_keywords = torch.zeros(len(catalog.card_ids), len(KEYWORDS))
            for i, card in enumerate(catalog.card_ids[2:], 2):
                card_keywords[i] = torch.tensor(
                    keyword_features(
                        catalog.entries[card]["definition"].get("keywords", [])
                    )
                )
            for name, table in (
                ("keyword_effect_token_table", keyword_tokens),
                ("keyword_effect_number_table", keyword_numbers),
                ("keyword_scripted", keyword_tokens.ne(0).any(1, keepdim=True).float()),
                ("card_keyword_table", card_keywords),
            ):
                self.register_buffer(name, table, persistent=False)
            used_effects = max(int(effect_tokens_table.ne(0).sum(1).max()), 1)
            self.register_buffer(
                "card_effect_token_table",
                effect_tokens_table[:, :used_effects],
                persistent=False,
            )
            self.register_buffer(
                "card_effect_number_table",
                effect_numbers_table[:, :used_effects],
                persistent=False,
            )
            self.register_buffer(
                "card_effect_reference_table",
                effect_references_table[:, :used_effects],
                persistent=False,
            )
            # A script names another card by ID and the engine looks it up.
            # The model does the same: the referenced card's own encoding is
            # placed at the ``<card>`` token (see _card_values).
            self.card_reference = nn.Linear(hidden, config.text_dim, bias=False)
            self.card_effects = EffectTextEncoder(
                len(effect_indices), config.text_dim, hidden
            )
            if config.effect_word_dim:
                self.register_buffer(
                    "effect_word_vectors",
                    torch.zeros(len(effect_indices), config.effect_word_dim),
                )
                self.effect_word_projection = nn.Sequential(
                    nn.Linear(config.effect_word_dim, hidden),
                    nn.GELU(),
                    nn.Linear(hidden, config.text_dim),
                )
                # The learned part is a correction to the pretrained vector.
                # A word that training never shows keeps a correction of zero
                # instead of an untrained random embedding.
                nn.init.zeros_(self.card_effects.words.weight)
                if not config.effect_word_learned:
                    self.card_effects.words.weight.requires_grad_(False)
            if config.card_vector_dim:
                self.register_buffer(
                    "card_vectors",
                    torch.zeros(len(catalog.card_ids), config.card_vector_dim),
                )
                self.card_vector_projection = nn.Sequential(
                    nn.Linear(config.card_vector_dim, hidden),
                    nn.GELU(),
                    nn.LayerNorm(hidden),
                )
            self.entity_slot = nn.Embedding(SLOT_COUNT, hidden, padding_idx=0)
            self.action_neighbor = nn.Sequential(
                nn.Linear(hidden * 2, hidden), nn.GELU()
            )
            # One replace/keep score per opening-hand card; see policy_value.
            self.mulligan_scorer = nn.Sequential(
                nn.Linear(hidden * 3, hidden), nn.GELU(), nn.Linear(hidden, 1)
            )
            entity_extra = len(AREAS) + DERIVED_DIM
        else:
            entity_extra = 0
        self.card_semantic = nn.Sequential(
            nn.Linear(STATIC_DIM, hidden), nn.GELU(), nn.LayerNorm(hidden)
        )
        # Kept as an inert migration surface, never used by the semantic policy.
        self.card_id_embedding = nn.Embedding(
            len(catalog.card_ids), hidden, padding_idx=0
        )
        nn.init.zeros_(self.card_id_embedding.weight)
        self.card_id_embedding.weight.requires_grad_(False)
        self._card_cache = None
        self._card_cache_signature = None
        self._keyword_cache = None
        self._keyword_cache_signature = None

        self.entity_state = nn.Sequential(
            nn.Linear(
                config.entity_state_dim + len(KEYWORDS) + len(KINDS) + entity_extra,
                hidden,
            ),
            nn.GELU(),
        )
        layer = nn.TransformerEncoderLayer(
            hidden,
            config.attention_heads,
            hidden * 3,
            config.dropout,
            batch_first=True,
            norm_first=True,
        )
        self.entity_encoder = nn.TransformerEncoder(
            layer, config.transformer_layers, enable_nested_tensor=False
        )
        self.global_encoder = nn.Sequential(
            nn.Linear(config.global_dim + len(CLASSES) * 2, hidden),
            nn.GELU(),
            nn.LayerNorm(hidden),
        )
        self.history_kind = nn.Embedding(len(EVENT_KINDS) + 1, hidden)
        self.history_role = nn.Embedding(len(ROLES) + 1, hidden, padding_idx=0)
        self.history_zone = nn.Embedding(len(ZONES) + 1, hidden, padding_idx=0)
        self.history_participant = nn.Sequential(
            nn.Linear(hidden * 3 + 1, hidden), nn.GELU()
        )
        self.history_numeric = nn.Linear(
            config.history_numeric_dim + len(KEYWORDS), hidden
        )
        self.history_encoder = nn.TransformerEncoder(
            layer, 1, enable_nested_tensor=False
        )
        self.memory_group = nn.Embedding(len(HISTORY_GROUPS) * 2, hidden)
        self.memory_item = nn.Sequential(nn.Linear(hidden * 2 + 2, hidden), nn.GELU())
        self.fact_text = EffectTextEncoder(257, 16, hidden)
        self.fact_item = nn.Sequential(nn.Linear(hidden * 2 + 3, hidden), nn.GELU())
        if config.extended_semantics:
            self.known_item = nn.Sequential(nn.Linear(hidden * 4 + 2, hidden), nn.GELU())
        self.context = nn.Sequential(
            nn.Linear(hidden * 5, hidden * 2), nn.GELU(), nn.LayerNorm(hidden * 2)
        )
        self.action_kind = nn.Embedding(len(ACTION_KINDS), hidden)
        self.action_numeric = nn.Linear(config.action_numeric_dim, hidden)
        self.action_scorer = nn.Sequential(
            nn.Linear(hidden * (8 if config.structured_semantics else 7), hidden * 2),
            nn.GELU(),
            nn.Dropout(config.dropout),
            nn.Linear(hidden * 2, hidden),
            nn.GELU(),
            nn.Linear(hidden, 1),
        )
        self.value_head = nn.Sequential(
            nn.Linear(hidden * 2, hidden), nn.GELU(), nn.Linear(hidden, 1)
        )
        nn.init.zeros_(self.value_head[-1].weight)
        nn.init.zeros_(self.value_head[-1].bias)
        self._forward_faces = None
        if config.hidden_cards:
            from .hidden import STATE_DIM, FaceHead

            self.hidden_state = nn.Linear(STATE_DIM, hidden)
            self.hidden_source = nn.Linear(hidden, hidden, bias=False)
            # What the face-down cards add to the context starts at nothing,
            # so a model that is given them starts out playing as before.
            self.hidden_context = nn.Linear(hidden, hidden * 2)
            nn.init.zeros_(self.hidden_context.weight)
            nn.init.zeros_(self.hidden_context.bias)
            self.face_head = FaceHead(hidden)
        if config.transition_head:
            from .transition import TransitionHead

            self.transition_head = TransitionHead(
                hidden,
                hidden * (8 if config.structured_semantics else 7),
                config.attention_heads,
                config.dropout,
            )

    def _card_values(
        self, indices: torch.Tensor | None, keyword_values: torch.Tensor | None
    ) -> torch.Tensor:
        """Static card semantics for the selected rows, or for the whole table."""
        select = (lambda table: table) if indices is None else (lambda table: table[indices])
        values = self.card_semantic(select(self.card_feature_table))
        if not self.config.structured_semantics:
            return values + self.card_text(
                select(self.card_token_table), select(self.card_number_table)
            )
        # v5 reads what the card does from its module and its keywords'
        # modules. Printed card text is an input only with ``printed_text``.
        values = values + select(self.card_keyword_table) @ keyword_values
        if self.config.printed_text:
            values = values + self.card_text(
                select(self.card_token_table), select(self.card_number_table)
            )
        if self.config.card_vector_dim:
            values = values + self.card_vector_projection(select(self.card_vectors))
        tokens = select(self.card_effect_token_table)
        numbers = select(self.card_effect_number_table)
        references = select(self.card_effect_reference_table)
        referenced = references.unique()
        referenced = referenced[referenced.gt(0)]
        if not referenced.numel():
            return values + self._effect_values(tokens, numbers)
        # First pass: the referenced cards on their own, one level deep.
        base = (
            self.card_semantic(self.card_feature_table[referenced])
            + self.card_keyword_table[referenced] @ keyword_values
            + (
                self.card_vector_projection(self.card_vectors[referenced])
                if self.config.card_vector_dim
                else 0
            )
            + (
                self.card_text(
                    self.card_token_table[referenced], self.card_number_table[referenced]
                )
                if self.config.printed_text
                else 0
            )
            + self._effect_values(
                self.card_effect_token_table[referenced],
                self.card_effect_number_table[referenced],
            )
        )
        lookup = base.new_zeros(self.card_feature_table.shape[0], base.shape[-1])
        lookup = lookup.index_copy(0, referenced, base)
        # Second pass: each program reads those encodings where it names them.
        return values + self._effect_values(tokens, numbers, references, lookup)

    def _keyword_values(self) -> torch.Tensor | None:
        """One vector per keyword, from its module; zero if it has no script.

        Computed once per forward pass by the caller. Without gradients the
        result only depends on the encoder weights and is cached like cards.
        """
        if not self.config.structured_semantics:
            return None
        caching = not self.training and not torch.is_grad_enabled()
        signature = (
            self.keyword_scripted.device,
            tuple(p._version for p in self._effect_parameters()),
        )
        if caching and signature == self._keyword_cache_signature:
            return self._keyword_cache
        values = (
            self._effect_values(
                self.keyword_effect_token_table, self.keyword_effect_number_table
            )
            * self.keyword_scripted
        )
        if caching:
            self._keyword_cache, self._keyword_cache_signature = values, signature
        return values

    def _effect_parameters(self) -> list[torch.Tensor]:
        """Everything a program's encoding depends on; keys the caches."""
        parameters = list(self.card_effects.parameters())
        if self.config.effect_word_dim:
            parameters.extend(self.effect_word_projection.parameters())
            parameters.append(self.effect_word_vectors)
        return parameters

    def _effect_values(
        self,
        tokens: torch.Tensor,
        numbers: torch.Tensor,
        references: torch.Tensor | None = None,
        lookup: torch.Tensor | None = None,
    ) -> torch.Tensor:
        """Encode programs in length-sorted chunks.

        A few modules are an order of magnitude longer than the median; padding
        every card to the longest one would dominate the cost of this encoder.
        Padding is masked, so chunking does not change any card's value.
        """
        lengths = tokens.ne(0).sum(1)
        order = lengths.argsort()
        output = None
        pretrained = (
            self.effect_word_projection(self.effect_word_vectors)
            if self.config.effect_word_dim
            else None
        )
        for chunk in order.split(64):
            length = max(int(lengths[chunk].max()), 1)
            extra = None
            if references is not None:
                named = references[chunk, :length]
                if named.any():
                    extra = self.card_reference(lookup[named]) * named.gt(0).unsqueeze(-1)
            if pretrained is not None:
                words = pretrained[tokens[chunk, :length]]
                extra = words if extra is None else extra + words
            encoded = self.card_effects(
                tokens[chunk, :length], numbers[chunk, :length], extra
            )
            if output is None:
                output = encoded.new_zeros(tokens.shape[0], encoded.shape[-1])
            output = output.index_copy(0, chunk, encoded)
        return output

    def drop_caches(self) -> None:
        """Forget what was computed from the parameters.

        The caches notice a parameter this process changed. Parameters that
        live in memory shared with another process change without that.
        """
        self._card_cache = self._card_cache_signature = None
        self._keyword_cache = self._keyword_cache_signature = None

    def _semantic_card_table(
        self,
        used_cards: torch.Tensor | None = None,
        keyword_values: torch.Tensor | None = None,
    ) -> torch.Tensor:
        if keyword_values is None:
            keyword_values = self._keyword_values()
        if used_cards is not None:
            indices = used_cards.unique()
            values = self._card_values(indices, keyword_values)
            values = values * indices.gt(0).unsqueeze(-1)
            return values.new_zeros(
                self.card_feature_table.shape[0], self.config.hidden_dim
            ).index_copy(0, indices, values)
        parameters = [*self.card_text.parameters(), *self.card_semantic.parameters()]
        if self.config.structured_semantics:
            parameters.extend(self._effect_parameters())
            parameters.extend(self.card_reference.parameters())
            if self.config.card_vector_dim:
                parameters.extend(self.card_vector_projection.parameters())
                parameters.append(self.card_vectors)
        device_type = self.card_feature_table.device.type
        autocast = torch.is_autocast_enabled(device_type)
        signature = (
            self.card_feature_table.device,
            self.card_feature_table.dtype,
            torch.get_autocast_dtype(device_type) if autocast else None,
            tuple(p._version for p in parameters),
        )
        caching = not self.training and not torch.is_grad_enabled()
        if (
            caching
            and signature == self._card_cache_signature
            and self._card_cache is not None
        ):
            return self._card_cache
        values = self._card_values(None, keyword_values)
        values = values * torch.arange(values.shape[0], device=values.device).gt(
            0
        ).unsqueeze(-1)
        if caching:
            self._card_cache, self._card_cache_signature = values, signature
        return values

    @staticmethod
    def _references(entity: torch.Tensor, refs: torch.Tensor) -> torch.Tensor:
        batch = torch.arange(entity.shape[0], device=entity.device).reshape(
            -1, *([1] * (refs.ndim - 1))
        )
        return entity[batch, refs.clamp_min(0)] * refs.ge(0).unsqueeze(-1)

    def _choice_text(self, tokens: torch.Tensor, numbers: torch.Tensor) -> torch.Tensor:
        shape = tokens.shape[:2]
        flat = tokens.flatten(0, 1)
        active = flat.ne(0).any(-1)
        result = self.card_feature_table.new_zeros(flat.shape[0], self.config.hidden_dim)
        if active.any():
            result[active] = self.card_text(flat[active], numbers.flatten(0, 1)[active]).to(result.dtype)
        return result.reshape(*shape, -1)

    def _encode_semantic_state(
        self, batch: dict[str, torch.Tensor]
    ) -> tuple[torch.Tensor, torch.Tensor]:
        # Compute static semantics once per forward, not once per occurrence.
        used_cards = None
        if torch.is_grad_enabled() or self.training:
            # Card encoders act independently on each row. Unreferenced rows
            # have zero gradients, so avoid evaluating them during learning.
            used_cards = torch.cat(
                [
                    batch[key].flatten()
                    for key in (
                        "entity_cards",
                        "entity_public_cards",
                        "deck_cards",
                        "history_cards",
                        "memory_cards",
                        "action_semantic_cards",
                    )
                ]
            )
            if self.config.turn_horizon:
                used_cards = torch.cat([used_cards, batch["trace_cards"].flatten()])
            if self.config.extended_semantics:
                used_cards = torch.cat([used_cards, batch["known_cards"].flatten(), batch["known_source_cards"].flatten()])
            if self.config.hidden_cards:
                used_cards = torch.cat(
                    [
                        used_cards,
                        *(
                            batch[key].flatten()
                            for key in ("hidden_cards", "hidden_sources", "hidden_candidates")
                        ),
                    ]
                )
        keyword_values = self._keyword_values()
        table = self._semantic_card_table(used_cards, keyword_values)
        card = lambda key: table[batch[key]]
        public = (
            card("entity_public_cards") * batch["entity_public_card_mask"].unsqueeze(-1)
        ).sum(2)
        entity_inputs = [
            batch["entity_state"],
            batch["entity_keywords"],
            batch["entity_kinds"],
        ]
        if self.config.structured_semantics:
            entity_inputs.extend((batch["entity_areas"], batch["entity_derived"]))
        entity = (
            card("entity_cards")
            + public
            + self.entity_state(torch.cat(entity_inputs, -1))
        )
        if self.config.structured_semantics:
            entity = (
                entity
                + self.entity_slot(batch["entity_slots"])
                # Keywords the entity has now, including granted ones.
                + batch["entity_keywords"] @ keyword_values
            )
        global_context = self.global_encoder(
            torch.cat((batch["global_state"], batch["player_classes"].flatten(1)), -1)
        )
        deck_context = self._masked_mean(card("deck_cards"), batch["deck_mask"])
        state_tokens = torch.cat(
            (entity, global_context[:, None], deck_context[:, None]), 1
        )
        state_mask = torch.cat(
            (
                batch["entity_mask"],
                torch.ones(entity.shape[0], 2, dtype=torch.bool, device=entity.device),
            ),
            1,
        )
        face_up = state_tokens.shape[1]
        if self.config.hidden_cards:
            face_down = (
                card("hidden_cards")
                + self.hidden_source(card("hidden_sources"))
                + self.hidden_state(batch["hidden_state"])
            )
            state_tokens = torch.cat((state_tokens, face_down), 1)
            state_mask = torch.cat((state_mask, batch["hidden_mask"]), 1)
            # A face-down card reads the table; the table does not read it.
            # Face-up tokens then come out exactly as they would without it.
            is_face_down = torch.arange(state_tokens.shape[1], device=entity.device).ge(face_up)
            state_tokens = self.entity_encoder(
                state_tokens,
                mask=~is_face_down[:, None] & is_face_down[None, :],
                src_key_padding_mask=~state_mask,
            )
        else:
            state_tokens = self.entity_encoder(
                state_tokens, src_key_padding_mask=~state_mask
            )
        entity = state_tokens[:, : entity.shape[1]]
        entity_context = self._masked_mean(
            state_tokens[:, :face_up], state_mask[:, :face_up]
        )

        participant = self.history_participant(
            torch.cat(
                (
                    card("history_cards"),
                    self.history_role(batch["history_roles"]),
                    self._references(entity, batch["history_refs"]),
                    batch["history_entity_values"],
                ),
                -1,
            )
        )
        participant_mask = batch["history_card_mask"].unsqueeze(-1)
        event_cards = (participant * participant_mask).sum(2) / participant_mask.sum(
            2
        ).clamp_min(1)
        history = (
            self.history_kind(batch["history_kinds"])
            + event_cards
            + self.history_numeric(
                torch.cat((batch["history_numeric"], batch["history_keywords"]), -1)
            )
        )
        # Preserve from/to direction rather than summing interchangeable zones.
        zones = self.history_zone(batch["history_zones"])
        history = history + zones[:, :, 0] - zones[:, :, 1]
        history = self.history_encoder(
            history, src_key_padding_mask=~batch["history_mask"]
        )
        history_context = self._masked_mean(history, batch["history_mask"])

        counts = batch["memory_counts"]
        memory = self.memory_item(
            torch.cat(
                (
                    card("memory_cards"),
                    self.memory_group(batch["memory_groups"]),
                    (counts / 10).unsqueeze(-1),
                    counts.log1p().unsqueeze(-1),
                ),
                -1,
            )
        )
        memory_context = (memory * batch["memory_mask"].unsqueeze(-1)).sum(1) / 20

        fact_bytes = batch["fact_bytes"]
        flat_bytes = fact_bytes.flatten(0, 1)
        facts = self.fact_text(
            flat_bytes, torch.zeros(*flat_bytes.shape, 2, device=entity.device)
        ).reshape(entity.shape[0], fact_bytes.shape[1], -1)
        facts = self.fact_item(
            torch.cat(
                (
                    facts,
                    self._references(entity, batch["fact_entities"]),
                    batch["fact_values"],
                ),
                -1,
            )
        )
        memory_context = (
            memory_context + (facts * batch["fact_mask"].unsqueeze(-1)).sum(1) / 10
        )
        if self.config.extended_semantics:
            selected = (card("known_cards") * batch["known_card_mask"].unsqueeze(-1)).sum(2)
            known = self.known_item(torch.cat((selected, card("known_source_cards"),
                self._references(entity, batch["known_refs"]),
                self._choice_text(batch["known_text_tokens"], batch["known_text_numbers"]),
                batch["known_numeric"]), -1))
            memory_context = memory_context + (known * batch["known_mask"].unsqueeze(-1)).sum(1) / 10

        # A discovered option set is part of the state, including for the critic.
        options = card("action_semantic_cards")
        option_mask = batch["action_semantic_card_mask"] & batch[
            "action_mask"
        ].unsqueeze(-1)
        options = (options * option_mask.unsqueeze(-1)).sum((1, 2)) / option_mask.sum(
            (1, 2)
        ).clamp_min(1).unsqueeze(-1)
        if self.config.extended_semantics:
            texts = self._choice_text(batch["action_text_tokens"], batch["action_text_numbers"])
            text_mask = batch["action_text_tokens"].ne(0).any(-1) & batch["action_mask"]
            options = options + (texts * text_mask.unsqueeze(-1)).sum(1) / text_mask.sum(1).clamp_min(1).unsqueeze(-1)
        context = self.context(
            torch.cat(
                (
                    entity_context,
                    history_context,
                    memory_context,
                    deck_context,
                    options,
                ),
                -1,
            )
        )
        if self.config.turn_horizon:
            context = context + self.turn_memory(batch, card("trace_cards"), context)
        if self.config.hidden_cards:
            places = state_tokens[:, face_up:]
            context = context + self.hidden_context(
                self._masked_mean(places, batch["hidden_mask"])
            )
            # The guess is read off the same pass. It learns from the places
            # and the table as they are; it does not reshape the context the
            # policy and the value are read from.
            self._forward_faces = self.face_head(
                places,
                context.detach(),
                table[batch["hidden_candidates"]],
                batch["hidden_candidate_state"],
                batch["hidden_candidate_mask"],
            )
        # policy_value also encodes action semantics; reuse this differentiable table.
        self._forward_card_table = table
        return entity, context
