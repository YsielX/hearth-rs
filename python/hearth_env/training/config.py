from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class ModelConfig:
    architecture_version: int = 3
    allow_concede: bool = True
    extended_semantics: bool = False
    # Tensor v5: Lua effect programs replace card text; one-hot areas, slot
    # embeddings, derived actionability, placement neighbours and a per-card
    # mulligan policy. ``keyword_effects`` holds the keyword modules' programs
    # (see lua_effects.keyword_effects) so a checkpoint is self-contained.
    structured_semantics: bool = False
    effect_vocabulary: tuple[str, ...] = ()
    keyword_effects: tuple[tuple[str, tuple[tuple[str, float, float], ...]], ...] = ()
    max_effect_tokens: int = 256
    # Auxiliary head that predicts the state after the chosen action
    # (see transition.py). It shares the state encoder and is never used to act.
    transition_head: bool = False
    # Regress action values from validated, multi-action searches.
    sequence_head: bool = False
    # v7. A positive horizon enables the full decision trace and the
    # counterfactual / self-play time-to-outcome predictions.
    turn_horizon: int = 0
    # Face-down cards as state tokens, and a head that guesses their faces
    # among the cards of the opponent's deck list (see hidden.py).
    hidden_cards: bool = False
    max_hidden: int = 24
    # Frozen vectors from a pretrained language model (pretrained_vectors.py),
    # stored in the checkpoint. Zero disables an input. With
    # ``effect_word_learned=False`` an effect word is represented by its
    # pretrained vector alone, so no parameter belongs to a single word.
    effect_word_dim: int = 0
    effect_word_learned: bool = True
    card_vector_dim: int = 0
    # Structured semantics reads cards from their scripts alone. With this
    # option the printed text is encoded as well and added to the card, as in
    # v4, to measure what the text still adds on top of the scripts.
    printed_text: bool = False
    max_choice_tokens: int = 256
    max_known_choices: int = 256
    text_vocabulary: tuple[str, ...] = ()
    text_dim: int = 48
    max_card_tokens: int = 256
    max_memory: int = 512
    max_facts: int = 96
    hidden_dim: int = 128
    card_hash_dim: int = 256
    entity_state_dim: int = 32
    global_dim: int = 40
    history_numeric_dim: int = 14
    action_numeric_dim: int = 9
    max_entities: int = 64
    max_entity_cards: int = 16
    max_history: int = 96
    max_history_entities: int = 16
    max_deck_cards: int = 40
    max_action_sources: int = 10
    max_action_cards: int = 4
    transformer_layers: int = 2
    attention_heads: int = 4
    dropout: float = 0.1

    def __post_init__(self) -> None:
        if self.turn_horizon < 0 or (self.turn_horizon and self.architecture_version != 3):
            raise ValueError("turn memory requires semantic actions and a positive horizon")
        if self.sequence_head and self.architecture_version != 3:
            raise ValueError("sequence values require semantic actions")
        if self.structured_semantics and not (
            self.extended_semantics and self.architecture_version == 3
        ):
            raise ValueError(
                "structured semantics extends the v4 extended semantic architecture"
            )
        if (self.effect_word_dim or self.card_vector_dim) and not self.structured_semantics:
            raise ValueError("pretrained vectors are inputs of structured semantics")
        if self.hidden_cards and self.architecture_version != 3:
            raise ValueError("face-down card tokens extend the semantic architecture")
        if self.printed_text and not self.structured_semantics:
            raise ValueError("printed_text is an option of structured semantics; v4 always reads text")

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        return result

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> ModelConfig:
        value = dict(value)
        value.setdefault("architecture_version", 2)
        value["text_vocabulary"] = tuple(value.get("text_vocabulary", ()))
        value["effect_vocabulary"] = tuple(value.get("effect_vocabulary", ()))
        value["keyword_effects"] = tuple(
            (keyword, tuple(tuple(token) for token in program))
            for keyword, program in value.get("keyword_effects", ())
        )
        return cls(**value)


@dataclass
class TrainConfig:
    excluded_cards: tuple[str, ...] = ()
    device: str = "auto"
    seed: int = 0
    bc_learning_rate: float = 3e-4
    dmc_learning_rate: float = 1e-5
    ppo_learning_rate: float = 3e-5
    weight_decay: float = 1e-4
    batch_size: int = 128
    grad_clip: float = 1.0
    amp: bool = True
    bc_epochs: int = 3
    dmc_iterations: int = 1000
    ppo_iterations: int = 1000
    episodes_per_iteration: int = 64
    updates_per_iteration: int = 128
    replay_capacity: int = 500_000
    replay_warmup: int = 2_000
    epsilon_start: float = 0.25
    epsilon_end: float = 0.05
    epsilon_decay_iterations: int = 500
    workers: int = 0
    checkpoint_every: int = 10
    league_snapshot_every: int = 25
    max_steps: int = 1000
    history_limit: int | None = 96
    bc_regularization_start: float = 0.2
    bc_regularization_end: float = 0.05
    ppo_epochs: int = 4
    ppo_temperature: float = 1.0
    ppo_clip: float = 0.2
    value_clip: float = 0.2
    value_coefficient: float = 0.5
    entropy_coefficient: float = 0.01
    gamma: float = 1.0
    gae_lambda: float = 0.98
    reference_kl_coefficient: float = 0.0
    ppo_bc_coefficient: float = 0.0
    # Weight of the next-state prediction loss on PPO's own decisions
    # (transition.py). Needs a model with a transition head.
    transition_coefficient: float = 0.0
    # Weight of the loss for guessing face-down cards (hidden.py). Needs a
    # model with ``hidden_cards`` and rollouts that recorded the true faces.
    hidden_coefficient: float = 0.0

    def __post_init__(self) -> None:
        if not math.isfinite(self.ppo_temperature) or self.ppo_temperature <= 0:
            raise ValueError("PPO temperature must be positive and finite")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def resolve_device(requested: str) -> str:
    if requested != "auto":
        return requested
    import torch

    if torch.cuda.is_available():
        return "cuda"
    if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
        return "mps"
    return "cpu"
