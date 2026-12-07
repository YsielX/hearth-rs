"""Player-owned choice memory and semantic action descriptions (tensor v4)."""

from __future__ import annotations

import torch

from .semantics import effect_tokens


def augment(tensorizer, decision, out):
    cfg, catalog = tensorizer.config, tensorizer.catalog
    obs = decision["observation"]
    indices = {word: i for i, word in enumerate(cfg.text_vocabulary)}

    def encode(text, tokens, numbers):
        words = effect_tokens(text)
        if len(words) > cfg.max_choice_tokens:
            raise ValueError("choice text exceeds configured capacity")
        for j, (word, numeric) in enumerate(words):
            tokens[j] = indices.get(word, 1)
            numbers[j] = torch.tensor(numeric)

    actions = decision["actions"]
    pending = obs.get("pending_choice") or {}
    out["action_text_tokens"] = torch.zeros(
        len(actions), cfg.max_choice_tokens, dtype=torch.long
    )
    out["action_text_numbers"] = torch.zeros(len(actions), cfg.max_choice_tokens, 2)
    for i, action in enumerate(actions):
        text = str(action.get("card_action") or "")
        if action.get("choice_index") is not None:
            option = pending["options"][action["choice_index"]]
            # Native label is observable data; the arbitrary array index is not.
            text = str(pending.get("prompt", "")) + ". " + str(option.get("label", ""))
        encode(text, out["action_text_tokens"][i], out["action_text_numbers"][i])
    memories = obs.get("known_choices", [])
    if len(memories) > cfg.max_known_choices:
        raise ValueError("known choice memory capacity exceeded")
    n = max(len(memories), 1)
    out["known_mask"] = torch.zeros(n, dtype=torch.bool)
    out["known_cards"] = torch.zeros(n, cfg.max_action_cards, dtype=torch.long)
    out["known_card_mask"] = torch.zeros(n, cfg.max_action_cards, dtype=torch.bool)
    out["known_source_cards"] = torch.zeros(n, dtype=torch.long)
    out["known_refs"] = torch.full((n,), -1, dtype=torch.long)
    out["known_numeric"] = torch.zeros(n, 2)
    out["known_text_tokens"] = torch.zeros(n, cfg.max_choice_tokens, dtype=torch.long)
    out["known_text_numbers"] = torch.zeros(n, cfg.max_choice_tokens, 2)
    refs = {e["entity"]: i for i, e in enumerate(obs["entities"])}
    for i, memory in enumerate(memories):
        option, source = memory["option"], memory.get("source") or {}
        ids = list(
            dict.fromkeys(
                [
                    *(option.get("semantic_card_ids") or []),
                    *(
                        [(option.get("value") or {}).get("card_id")]
                        if (option.get("value") or {}).get("card_id")
                        else []
                    ),
                ]
            )
        )
        if len(ids) > cfg.max_action_cards:
            raise ValueError("known choice card capacity exceeded")
        for j, card in enumerate(ids):
            out["known_cards"][i, j] = catalog.index(card)
            out["known_card_mask"][i, j] = True
        out["known_source_cards"][i] = catalog.index(source.get("card_id"))
        out["known_refs"][i] = refs.get(source.get("entity"), -1)
        out["known_numeric"][i] = torch.tensor(
            [memory.get("turn", 0) / 60, i / max(len(memories), 1)]
        )
        out["known_mask"][i] = True
        encode(
            memory.get("prompt", "") + ". " + option.get("label", ""),
            out["known_text_tokens"][i],
            out["known_text_numbers"][i],
        )


def pad_memories(samples):
    """Variable-length memory is padded only within the current minibatch."""
    n = max(s["known_mask"].shape[0] for s in samples)
    result = []
    for sample in samples:
        copy = dict(sample)
        for key, value in sample.items():
            if key.startswith("known_") and value.shape[0] != n:
                padded = torch.full(
                    (n, *value.shape[1:]),
                    -1 if key == "known_refs" else 0,
                    dtype=value.dtype,
                )
                padded[: value.shape[0]] = value
                copy[key] = padded
        result.append(copy)
    return result
