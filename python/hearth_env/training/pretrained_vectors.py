"""Vectors of card scripts and effect words from a pretrained language model.

The effect encoder is trained from scratch, so a word it has not met in
training is noise to it. A pretrained code-aware model already places
``deal_damage`` near ``damage_all`` and far from ``draw``. This script stores
its vectors once; they are inputs, the language model is not needed again.

Two tables are written:

* ``word_vectors``: one row per effect word (``ctx:summon``, ``hook:on_play``);
* ``card_vectors``: one row per card, from the Lua that implements it with
  names, printed text and comments removed, followed by the code of the
  cards it names.

Needs the ``transformers`` package, which training itself does not use.
"""

from __future__ import annotations

import argparse
import re
import time
from pathlib import Path

import torch

from hearth_env import HearthEnv

from .adaptive import deck_paths
from .catalog import CardCatalog
from .decks import Deck, match_config
from .lua_effects import card_source, extract_cards, keyword_effects
from .semantics import KEYWORDS

_KINDS = {
    "ctx": "engine call ctx:{name}",
    "lib": "library call cardlib.{name}",
    "hook": "card hook {name}",
    "field": "field .{name}",
    "key": "table key {name}",
    "str": 'string constant "{name}"',
    "ref": "names a {name} card",
    "refkw": "names a card with the keyword {name}",
    "def": "defines local variable {name}",
}


def api_notes(path: Path) -> dict[str, str]:
    """First documentation line that mentions each ``ctx:method``."""
    notes: dict[str, str] = {}
    if not path.exists():
        return notes
    for line in path.read_text(encoding="utf-8").splitlines():
        for name in re.findall(r"ctx:([a-z_0-9]+)", line):
            notes.setdefault(name, " ".join(line.split())[:300])
    return notes


def word_text(word: str, notes: dict[str, str]) -> str:
    kind, _, name = word.partition(":")
    if not name or kind not in _KINDS:
        return f"token {word}"
    text = _KINDS[kind].format(name=name)
    if kind == "ctx" and name in notes:
        text += " -- " + notes[name]
    return text


def card_texts(entries: dict[str, dict], limit: int) -> dict[str, str]:
    known = frozenset(entries)
    code = {
        card: card_source(str(entry.get("lua_source") or ""), card, known)
        for card, entry in entries.items()
    }
    references = extract_cards(entries)
    texts = {}
    for card, own in code.items():
        parts = [own]
        for named in dict.fromkeys(name for _, name in references[card][1]):
            if named != card and named in code:
                parts.append(f"-- card {named} named above:\n{code[named][:limit // 4]}")
        texts[card] = "\n".join(parts)[:limit]
    return texts


@torch.no_grad()
def embed(texts: list[str], model_name: str, *, batch_tokens: int, max_tokens: int,
          device: str) -> torch.Tensor:
    from transformers import AutoModel, AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(model_name, padding_side="left")
    model = AutoModel.from_pretrained(model_name).to(device).eval()
    order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
    output = None
    start = 0
    started = time.time()
    while start < len(order):
        # Texts are sorted by length; fill each batch to a token budget.
        longest = len(tokenizer(texts[order[start]])["input_ids"])
        size = 1
        while start + size < len(order) and (size + 1) * min(
            len(tokenizer(texts[order[start + size]])["input_ids"]), max_tokens
        ) <= batch_tokens:
            size += 1
        chunk = order[start : start + size]
        encoded = tokenizer(
            [texts[i] or " " for i in chunk], padding=True, truncation=True,
            max_length=max_tokens, return_tensors="pt",
        ).to(device)
        # Left padding puts every sequence's last real token in the last slot.
        vectors = model(**encoded).last_hidden_state[:, -1].float().cpu()
        vectors = torch.nn.functional.normalize(vectors, dim=-1)
        if output is None:
            output = torch.zeros(len(texts), vectors.shape[-1])
        output[chunk] = vectors
        start += size
        print(
            f"embedded {start}/{len(texts)} longest={longest} "
            f"minutes={(time.time() - started) / 60:.1f}",
            flush=True,
        )
    return output


def apply_vectors(model, catalog: CardCatalog, path: str | Path) -> dict[str, int]:
    """Copy stored vectors into a new model's tables; returns what was matched."""
    payload = torch.load(path, map_location="cpu", weights_only=False)
    if payload["pack_hash"] != catalog.pack_hash:
        raise ValueError("pretrained vectors were computed for a different card pack")
    matched = {}
    with torch.no_grad():
        if model.config.effect_word_dim:
            rows = {word: i for i, word in enumerate(payload["words"])}
            vocabulary = model.config.effect_vocabulary
            found = [(i, rows[word]) for i, word in enumerate(vocabulary) if word in rows]
            target, source = map(list, zip(*found, strict=True))
            model.effect_word_vectors[target] = payload["word_vectors"][source].to(
                model.effect_word_vectors
            )
            matched["words"] = len(found)
        if model.config.card_vector_dim:
            for card, vector in zip(payload["cards"], payload["card_vectors"], strict=True):
                model.card_vectors[catalog.index(card)] = vector.to(model.card_vectors)
            matched["cards"] = len(payload["cards"])
    return matched


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--output", required=True)
    parser.add_argument("--model", default="Qwen/Qwen3-Embedding-0.6B")
    parser.add_argument("--data", default="data")
    parser.add_argument("--decks", default="decks/frozen_throne")
    parser.add_argument("--api", default="docs/CARD_API.md")
    parser.add_argument("--max-characters", type=int, default=6000)
    parser.add_argument("--max-tokens", type=int, default=2048)
    parser.add_argument("--batch-tokens", type=int, default=8192)
    parser.add_argument("--device", default="cpu")
    parser.add_argument("--threads", type=int, default=16)
    args = parser.parse_args()
    torch.set_num_threads(args.threads)

    first = Deck.from_file(deck_paths(args.decks, "regular")[0])
    env = HearthEnv(args.data, match_config(first, first))
    catalog = CardCatalog.build(env.card_catalog, env.pack_hash)
    programs = [program for program, _ in extract_cards(catalog.entries).values()]
    programs += [
        [(word, (a, b)) for word, a, b in program]
        for _, program in keyword_effects(args.data, KEYWORDS)
    ]
    # Every word of every program, not only the model's vocabulary: a word
    # that is too rare to learn an embedding for still has a meaning here.
    words = sorted({word for program in programs for word, _ in program})
    notes = api_notes(Path(args.api))
    cards = sorted(catalog.entries)
    texts = card_texts(catalog.entries, args.max_characters)
    options = dict(
        batch_tokens=args.batch_tokens, max_tokens=args.max_tokens, device=args.device
    )
    word_vectors = embed([word_text(word, notes) for word in words], args.model, **options)
    card_vectors = embed([texts[card] for card in cards], args.model, **options)
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    torch.save(
        {
            "model": args.model,
            "pack_hash": env.pack_hash,
            "words": words,
            "word_vectors": word_vectors.half(),
            "cards": cards,
            "card_vectors": card_vectors.half(),
        },
        output,
    )
    print(f"wrote {output}: {len(words)} words, {len(cards)} cards, dim {word_vectors.shape[1]}")


if __name__ == "__main__":
    main()
