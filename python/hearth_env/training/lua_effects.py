"""Static effect programs extracted from card Lua modules (tensor v5).

Card text describes an effect for players; the Lua module *is* the effect.
This module turns a card's script into a short token sequence of hooks,
engine primitives, selectors, comparison operators and numeric literals. The
sequence feeds the same phrase encoder as card text, so a new card reuses the
primitives learned from existing cards without a per-card ID vector.

Extraction is lexical, not an interpreter: it keeps the order of calls inside
each hook and drops local variable names. Card names, IDs, sets and printed
metadata never become tokens. Cards built by a local constructor function get
that function's body with their own arguments substituted. Keyword modules are
extracted the same way, so a keyword contributes its rules, not just a flag.

Local variables keep what they refer to. A variable assigned once from a
read-only expression is replaced by that expression wherever it is used, so
``local weapon = ...; buff(ctx, weapon, 3, 0)`` reads "buff <the weapon> 3 0".
Other variables (counters, tables being filled, results of effects) become
numbered slots ``v1``, ``v2``: the name is gone, the identity is not.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any

EffectToken = tuple[str, tuple[float, float]]

_LEX = re.compile(
    r"""
    (?P<comment>--\[\[.*?\]\]|--[^\n]*)
  | (?P<string>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\[\[.*?\]\])
  | (?P<number>0[xX][0-9a-fA-F]+|\d+(?:\.\d+)?)
  | (?P<name>[A-Za-z_][A-Za-z0-9_]*)
  | (?P<op>==|~=|<=|>=|\.\.|[-+*/%\#<>=(){}\[\],.:;])
  | (?P<space>\s+)
    """,
    re.S | re.X,
)

# Presentation never describes behaviour; skipped wherever it appears.
PRESENTATION_FIELDS = frozenset(
    "api_version module_type id name text set rarity collectible localizations flavor artist".split()
)
# Printed statistics of the card itself are explicit static features, so they
# are skipped in the card's own table. In a nested table the same field names
# are behaviour: ``auras = { { attack = 1 } }`` is "+1 Attack".
METADATA_FIELDS = frozenset(
    """
    type class classes cost attack health armor spell_school tags keywords
    keyword_params rune_cost deck_allowances target_mode secret hero_power
    sideboard_size deck_size starting_health starting_hero
    """.split()
)
_CONTROL = frozenset({"if", "elseif", "else", "for", "while", "not", "and", "or"})
_SILENT = frozenset(
    """
    local end then do function return in nil true false break repeat until
    ipairs pairs tokens
    """.split()
)
_ROLES = frozenset({"self", "target", "event"})
_OPERATORS = frozenset({"==", "~=", "<=", ">=", "<", ">", "+", "-", "*", "/", "%", "#"})
_IDENTIFIER_STRING = re.compile(r"[a-z][a-z0-9_]*")
_UNARY_CONTEXT = frozenset({"=", "(", ",", "{", "[", "return", *_OPERATORS, *_CONTROL})
# Calls through these roots are engine or standard-library primitives. A call
# through any other table is a module-private helper and names nothing shared.
_LIBRARY_ROOTS = frozenset({"cardlib", "math", "table", "string"})
_BLOCK_OPENERS = frozenset({"function", "if", "do"})
_OPEN = {"(": ")", "{": "}", "[": "]"}
_INLINE_DEPTH = 3
# Context methods that only read state. An expression built from these can be
# moved to where its variable is used without changing what the script does.
_READ_ONLY = frozenset(
    """
    active_player adjacent_minions board board_position card_definition card_ids
    cards_added_to_hand cards_played cards_played_last_turn cards_played_this_turn
    characters collectible_cards combo_active controller deck discarded_card_ids
    discarded_cards enemy_characters enemy_minions entered_hand_this_turn entity
    friendly_minions get_data get_player_data graveyard hand has_enchantment_from
    hero_power_uses hero_was_healed_this_turn keyword_param last_spell_cast
    locations_played minion_death_records minions minions_died
    minions_died_this_turn minions_played minions_summoned opponent outcast_active
    overload_queued_total player resource resource_spent secrets sideboard
    spell_cast_records spells_cast starting_deck turn weapons_destroyed
    weapons_played
    """.split()
)
_INLINE_LIMIT = 16
_SLOT_LIMIT = 8
_BINARY = frozenset({"==", "~=", "<=", ">=", "<", ">", "+", "-", "*", "/", "%", ".."})
_LITERALS = frozenset({"nil", "true", "false"})
_UNBOUND = frozenset({"ctx", "_", "self", "target", "event", "cardlib", "math", "table", "string"})


def _lex(source: str) -> list[tuple[str, str]]:
    output = []
    for match in _LEX.finditer(source):
        kind = match.lastgroup
        if kind in {"comment", "space"} or kind is None:
            continue
        output.append((kind, match.group()))
    return output


def _matching(tokens: list[tuple[str, str]], start: int) -> int:
    """Index of the bracket closing the table opened at ``start``."""
    depth = 0
    for index in range(start, len(tokens)):
        value = tokens[index][1] if tokens[index][0] == "op" else ""
        if value == "{":
            depth += 1
        elif value == "}":
            depth -= 1
            if depth == 0:
                return index
    return len(tokens) - 1


def _string_value(raw: str) -> str:
    return raw[2:-2] if raw.startswith("[[") else raw[1:-1]


def _enclosing_table(tokens: list[tuple[str, str]], position: int) -> tuple[int, int] | None:
    stack = []
    for index, (kind, value) in enumerate(tokens[:position]):
        if kind != "op":
            continue
        if value == "{":
            stack.append(index)
        elif value == "}" and stack:
            stack.pop()
    if not stack:
        return None
    return stack[-1], _matching(tokens, stack[-1])


def _module_table(tokens: list[tuple[str, str]]) -> tuple[int, int] | None:
    """The table a module returns: ``return { ... }`` or ``return name``."""
    if len(tokens) < 2:
        return None
    if tokens[-1] == ("op", "}"):
        depth = 0
        for index in range(len(tokens) - 1, -1, -1):
            value = tokens[index][1] if tokens[index][0] == "op" else ""
            if value == "}":
                depth += 1
            elif value == "{":
                depth -= 1
                if depth == 0:
                    if index and tokens[index - 1] == ("name", "return"):
                        return index, len(tokens) - 1
                    return None
        return None
    if tokens[-2] == ("name", "return") and tokens[-1][0] == "name":
        name = tokens[-1]
        for index in range(len(tokens) - 2):
            if (
                tokens[index] == name
                and tokens[index + 1] == ("op", "=")
                and tokens[index + 2] == ("op", "{")
                and (index == 0 or tokens[index - 1][1] not in {".", ":"})
            ):
                return index + 2, _matching(tokens, index + 2)
    return None


def _local_functions(
    tokens: list[tuple[str, str]],
) -> dict[str, tuple[list[str], list[tuple[str, str]]]]:
    """Parameters and body of every ``local function name(...)`` in a module."""
    functions = {}
    for index in range(len(tokens) - 2):
        name = None
        if tokens[index] == ("name", "function") and tokens[index + 1][0] == "name":
            if tokens[index + 2] == ("op", "("):
                name, opening = tokens[index + 1][1], index + 2
        elif (
            tokens[index][0] == "name"
            and tokens[index + 1] == ("op", "=")
            and tokens[index + 2] == ("name", "function")
            and index
            and tokens[index - 1] == ("name", "local")
            and index + 3 < len(tokens)
            and tokens[index + 3] == ("op", "(")
        ):
            name, opening = tokens[index][1], index + 3
        if name is None:
            continue
        closing = next(
            (i for i in range(opening, len(tokens)) if tokens[i] == ("op", ")")), None
        )
        if closing is None:
            continue
        parameters = [v for k, v in tokens[opening + 1 : closing] if k == "name"]
        depth, end = 1, None
        for cursor in range(closing + 1, len(tokens)):
            kind, value = tokens[cursor]
            if kind != "name":
                continue
            if value in _BLOCK_OPENERS:
                depth += 1
            elif value == "end":
                depth -= 1
                if depth == 0:
                    end = cursor
                    break
        if end is not None:
            functions[name] = (parameters, tokens[closing + 1 : end])
    return functions


def _call_arguments(
    tokens: list[tuple[str, str]], opening: int
) -> tuple[list[list[tuple[str, str]]], int]:
    """Top-level arguments of the call whose ``(`` is at ``opening``."""
    arguments: list[list[tuple[str, str]]] = [[]]
    stack = []
    blocks = 0
    for cursor in range(opening, len(tokens)):
        kind, value = tokens[cursor]
        if kind == "op" and value in _OPEN:
            stack.append(_OPEN[value])
            if len(stack) == 1:
                continue
        elif kind == "op" and stack and value == stack[-1]:
            stack.pop()
            if not stack:
                return [a for a in arguments if a], cursor
        elif kind == "name" and value in _BLOCK_OPENERS:
            blocks += 1
        elif kind == "name" and value == "end":
            blocks -= 1
        elif kind == "op" and value == "," and len(stack) == 1 and blocks == 0:
            arguments.append([])
            continue
        arguments[-1].append(tokens[cursor])
    return [a for a in arguments if a], len(tokens) - 1


def _instantiate(
    name: str,
    arguments: list[list[tuple[str, str]]],
    functions: dict[str, tuple[list[str], list[tuple[str, str]]]],
    depth: int = 0,
) -> list[tuple[str, str]]:
    """A local function's body with its parameters replaced by call arguments."""
    parameters, body = functions[name]
    bound = dict(zip(parameters, arguments))
    output: list[tuple[str, str]] = []
    index = 0
    while index < len(body):
        kind, value = body[index]
        previous = body[index - 1][1] if index else ""
        following = body[index + 1][1] if index + 1 < len(body) else ""
        if kind == "name" and previous not in {".", ":"}:
            is_field = following == "=" and previous in {"{", ","}
            if (
                value in functions
                and value != name
                and following == "("
                and depth < _INLINE_DEPTH
            ):
                inner, closing = _call_arguments(body, index + 1)
                # Arguments may themselves mention this function's parameters.
                inner = [
                    [
                        replaced
                        for token in argument
                        for replaced in (
                            bound[token[1]]
                            if token[0] == "name" and token[1] in bound
                            else [token]
                        )
                    ]
                    for argument in inner
                ]
                output.extend(_instantiate(value, inner, functions, depth + 1))
                index = closing + 1
                continue
            if value in bound and not is_field:
                output.extend(bound[value])
                index += 1
                continue
        output.append(body[index])
        index += 1
    return output


def _constructed_card(
    tokens: list[tuple[str, str]], card_id: str
) -> list[tuple[str, str]] | None:
    """Scope of a card created as ``constructor("CARD_ID", ...)``."""
    functions = _local_functions(tokens)
    for index in range(len(tokens) - 2):
        if (
            tokens[index][0] == "name"
            and tokens[index][1] in functions
            and tokens[index + 1] == ("op", "(")
            and tokens[index + 2][0] == "string"
            and _string_value(tokens[index + 2][1]) == card_id
            and (index == 0 or tokens[index - 1] != ("name", "function"))
        ):
            arguments, _ = _call_arguments(tokens, index + 1)
            return _instantiate(tokens[index][1], arguments, functions)
    return None


def _card_scope(
    tokens: list[tuple[str, str]], card_id: str, known_cards: frozenset[str]
) -> list[tuple[str, str]]:
    """Tokens that implement ``card_id`` within a module shared with derivatives.

    Embedded derivative cards share their parent's file. A derivative owns only
    its own table; the module's returned card owns everything except the tables
    of its derivatives.
    """
    tables: dict[str, tuple[int, int]] = {}
    first = None
    for index in range(len(tokens) - 2):
        if (
            tokens[index] == ("name", "id")
            and tokens[index + 1] == ("op", "=")
            and tokens[index + 2][0] == "string"
        ):
            found = _string_value(tokens[index + 2][1])
            if found in known_cards and found not in tables:
                table = _enclosing_table(tokens, index)
                if table is not None:
                    tables[found] = table
                    first = first or found
    own = tables.get(card_id)
    if own is None:
        constructed = _constructed_card(tokens, card_id)
        if constructed is not None:
            return constructed
    module = _module_table(tokens)
    if own is None:
        primary = True
    elif module is not None:
        primary = own == module
    else:
        primary = card_id == first
    start, end = (0, len(tokens) - 1) if primary or own is None else own
    removed = sorted(
        table
        for other, table in tables.items()
        if other != card_id and start <= table[0] and table[1] <= end
        and not (own is not None and table[0] <= own[0] and own[1] <= table[1])
    )
    scoped = []
    index = start
    while index <= end:
        nested = next((b for a, b in removed if a == index), None)
        if nested is not None:
            scoped.append(("name", "__derivatives"))
            index = nested + 1
            continue
        scoped.append(tokens[index])
        index += 1
    return scoped


def _expression_end(tokens: list[tuple[str, str]], start: int) -> int:
    """Index just past the expression that begins at ``start``."""
    depth = 0
    complete = False
    index = start
    while index < len(tokens):
        kind, value = tokens[index]
        if kind == "name" and value == "function":
            blocks = 1
            index += 1
            while index < len(tokens) and blocks:
                inner_kind, inner = tokens[index]
                if inner_kind == "name" and inner in _BLOCK_OPENERS:
                    blocks += 1
                elif inner_kind == "name" and inner == "end":
                    blocks -= 1
                index += 1
            complete = True
            continue
        if kind == "op" and value in _OPEN:
            if depth == 0 and complete and value == "{":
                return index
            depth += 1
            complete = False
        elif kind == "op" and value in {")", "}", "]"}:
            if depth == 0:
                return index
            depth -= 1
            complete = True
        elif depth:
            pass
        elif kind == "op" and value == ",":
            return index
        elif kind == "op" and value in {".", ":"}:
            complete = False
        elif (kind == "op" and value in _BINARY) or (
            kind == "name" and value in {"and", "or"}
        ):
            if not complete and value != "-":
                return index
            complete = False
        elif kind == "op" and value == "#" or (kind == "name" and value == "not"):
            if complete:
                return index
        elif kind in {"name", "number", "string"}:
            if complete or (
                kind == "name" and value in _SILENT - _LITERALS and value != "function"
            ):
                return index
            complete = True
        else:
            return index
        index += 1
    return index


def _is_use(tokens: list[tuple[str, str]], index: int) -> bool:
    """Whether the name at ``index`` reads a variable (not a field or table key)."""
    previous = tokens[index - 1][1] if index else ""
    following = tokens[index + 1][1] if index + 1 < len(tokens) else ""
    if previous in {".", ":"}:
        return False
    return not (following == "=" and previous in {"{", ","})


def _read_only(expression: list[tuple[str, str]]) -> bool:
    for index, (kind, value) in enumerate(expression):
        previous = expression[index - 1][1] if index else ""
        following = expression[index + 1][1] if index + 1 < len(expression) else ""
        if kind == "op" and value == "{":
            return False
        if kind != "name":
            continue
        if value in {"function", "cardlib"}:
            return False
        if previous == ":" and following == "(" and value not in _READ_ONLY:
            return False
        if following == "(" and previous not in {":", "."}:
            return False  # a module-private helper: effect unknown
        if following == "." and previous not in {":", "."} and value not in {"math", "string"}:
            # ``value.field`` is fine; ``library.call(...)`` is not known pure.
            cursor = index + 1
            while (
                cursor + 1 < len(expression)
                and expression[cursor] == ("op", ".")
                and expression[cursor + 1][0] == "name"
            ):
                cursor += 2
            if cursor < len(expression) and expression[cursor] == ("op", "("):
                return False
    return True


def _resolve_locals(tokens: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Replace local variable names by what they stand for.

    The scan is linear, not block-scoped: a use refers to the latest definition
    above it, which is what Lua's scoping gives in all but contrived modules.
    """
    reassigned = {
        tokens[i][1]
        for i in range(len(tokens) - 1)
        if tokens[i][0] == "name"
        and tokens[i + 1] == ("op", "=")
        and (i == 0 or tokens[i - 1][1] not in {"local", ".", ":", "{", ","})
    }
    # The table a module returns is the card itself, not a value it computes.
    unbound = set(_UNBOUND)
    if len(tokens) >= 2 and tokens[-2] == ("name", "return") and tokens[-1][0] == "name":
        unbound.add(tokens[-1][1])
    bindings: dict[str, list[tuple[str, str]]] = {}
    slots: dict[str, int] = {}
    counter = 0

    def size(span: list[tuple[str, str]]) -> int:
        return sum(1 for kind, _ in span if kind != "op")

    def slot(name: str) -> tuple[str, str]:
        nonlocal counter
        counter += 1
        slots[name] = min(counter, _SLOT_LIMIT + 1)
        bindings.pop(name, None)
        return ("name", f"__def_v{slots[name]}")

    def substitute(span: list[tuple[str, str]]) -> list[tuple[str, str]]:
        output = []
        for position, token in enumerate(span):
            if token[0] == "name" and _is_use(span, position):
                if token[1] in bindings:
                    output.extend(bindings[token[1]])
                    continue
                if token[1] in slots:
                    output.append(("name", f"__v{slots[token[1]]}"))
                    continue
            output.append(token)
        return output

    def used_later(name: str, start: int) -> bool:
        for position in range(start, len(tokens)):
            if tokens[position] != ("name", name):
                continue
            if tokens[position - 1] == ("name", "local"):
                return False
            if _is_use(tokens, position):
                return True
        return False

    output: list[tuple[str, str]] = []
    index = 0
    while index < len(tokens):
        kind, value = tokens[index]
        following = tokens[index + 1] if index + 1 < len(tokens) else ("", "")
        if kind == "name" and value == "local" and following[0] == "name" and following[1] != "function":
            names = []
            cursor = index + 1
            while cursor < len(tokens) and tokens[cursor][0] == "name":
                names.append(tokens[cursor][1])
                cursor += 1
                if cursor < len(tokens) and tokens[cursor] == ("op", ","):
                    cursor += 1
                else:
                    break
            if cursor >= len(tokens) or tokens[cursor] != ("op", "="):
                output.extend(slot(name) for name in names if name != "_")
                index = cursor
                continue
            end = _expression_end(tokens, cursor + 1)
            expression = tokens[cursor + 1 : end]
            name = names[0]
            if name in unbound:
                index = cursor + 1
                continue
            if len(names) == 1 and name not in reassigned and _read_only(expression):
                resolved = substitute(expression)
                if not used_later(name, end):
                    # Nothing reads it: only the expression itself matters.
                    slots.pop(name, None)
                    bindings.pop(name, None)
                    index = cursor + 1
                    continue
                if size(resolved) <= _INLINE_LIMIT:
                    bindings[name] = resolved
                    slots.pop(name, None)
                    index = end
                    continue
            output.extend(slot(name) for name in names if name != "_")
            index = cursor + 1
            continue
        if kind == "name" and value == "for":
            names = []
            cursor = index + 1
            while cursor < len(tokens) and tokens[cursor][0] == "name" and tokens[cursor][1] != "in":
                names.append(tokens[cursor][1])
                cursor += 1
                if cursor < len(tokens) and tokens[cursor] == ("op", ","):
                    cursor += 1
                else:
                    break
            output.append(tokens[index])
            iterated = (
                cursor + 2 < len(tokens)
                and tokens[cursor] == ("name", "in")
                and tokens[cursor + 1][1] in {"ipairs", "pairs"}
                and tokens[cursor + 2] == ("op", "(")
            )
            if iterated:
                # ``for _, enemy in ipairs(selector)``: enemy is "each <selector>".
                closing = _call_arguments(tokens, cursor + 2)[1]
                collection = tokens[cursor + 3 : closing]
                element = names[-1]
                resolved = substitute(collection)
                for name in names[:-1]:
                    if name != "_":
                        output.append(slot(name))
                if (
                    element != "_"
                    and element not in reassigned
                    and _read_only(collection)
                    and size(resolved) < _INLINE_LIMIT
                ):
                    bindings[element] = [("name", "__each"), *resolved]
                    slots.pop(element, None)
                elif element != "_":
                    output.append(slot(element))
                index = cursor + 1
                continue
            output.extend(slot(name) for name in names if name != "_")
            index = cursor
            continue
        if kind == "name" and value == "function":
            # Skip an optional ``name`` / ``table.name`` and bind the parameters.
            cursor = index + 1
            while cursor < len(tokens) and tokens[cursor] != ("op", "("):
                if tokens[cursor][0] != "name" and tokens[cursor][1] not in {".", ":"}:
                    break
                cursor += 1
            output.extend(tokens[index:cursor])
            if cursor < len(tokens) and tokens[cursor] == ("op", "("):
                output.append(tokens[cursor])
                cursor += 1
                while cursor < len(tokens) and tokens[cursor] != ("op", ")"):
                    parameter = tokens[cursor]
                    if parameter[0] == "name" and parameter[1] not in unbound:
                        output.append(slot(parameter[1]))
                    else:
                        output.append(parameter)
                    cursor += 1
            index = cursor
            continue
        if kind == "name" and _is_use(tokens, index):
            if value in bindings:
                output.extend(bindings[value])
                index += 1
                continue
            if value in slots:
                assigned = following == ("op", "=")
                output.append(("name", f"__{'def_' if assigned else ''}v{slots[value]}"))
                index += 1
                continue
        output.append(tokens[index])
        index += 1
    return output


def _number(value: float) -> EffectToken:
    return (
        "<number>",
        (value / 20, math.copysign(math.log1p(abs(value)), value) / 5),
    )


def effect_program(
    source: str, card_id: str, definitions: dict[str, dict[str, Any]]
) -> list[EffectToken]:
    return effect_program_with_references(source, card_id, definitions)[0]


def effect_program_with_references(
    source: str, card_id: str, definitions: dict[str, dict[str, Any]]
) -> tuple[list[EffectToken], list[tuple[int, str]]]:
    """A card's program and, per ``<card>`` token position, the card it names."""
    scope = _card_scope(_lex(source), card_id, frozenset(definitions))
    return _emit(scope, definitions, card_id)


def module_program(source: str) -> list[EffectToken]:
    """Program of a whole module that defines exactly one thing, e.g. a keyword."""
    return _emit(_lex(source), {}, None)[0]


def _referenced_card(definition: dict[str, Any]) -> list[EffectToken]:
    """What a script-referenced card is: the "1/1 with Taunt" of a summon.

    The referenced card's own identity stays hidden; only the printed facts a
    player would read off the generated card are stated.
    """
    kind = str(definition.get("kind", "")).lower()
    output: list[EffectToken] = [("<card>", (0.0, 0.0)), (f"ref:{kind}", (0.0, 0.0))]
    output.append(_number(float(definition.get("cost", 0))))
    if kind in {"minion", "weapon", "location"}:
        output.append(_number(float(definition.get("attack", 0))))
        output.append(_number(float(definition.get("health", 0))))
    output.extend(
        (f"refkw:{keyword}", (0.0, 0.0))
        for keyword in sorted(definition.get("keywords", []))
    )
    return output


def _emit(
    tokens: list[tuple[str, str]],
    definitions: dict[str, dict[str, Any]],
    card_id: str | None,
) -> tuple[list[EffectToken], list[tuple[int, str]]]:
    tokens = _resolve_locals(tokens)
    output: list[EffectToken] = []
    references: list[tuple[int, str]] = []

    def emit(word: str) -> None:
        output.append((word, (0.0, 0.0)))

    def emit_resolved(name: str) -> bool:
        """Tokens that _resolve_locals left in place of a variable name."""
        if name == "__each":
            emit("each")
        elif name.startswith("__def_v"):
            emit("def:" + name[6:])
        elif name.startswith("__v"):
            emit(name[2:])
        else:
            return False
        return True

    index = 0
    previous = ""
    depth = 0
    while index < len(tokens):
        kind, value = tokens[index]
        following = tokens[index + 1][1] if index + 1 < len(tokens) else ""
        after = tokens[index + 2] if index + 2 < len(tokens) else ("", "")
        advance = 1
        if kind == "op" and value == "{":
            depth += 1
        elif kind == "op" and value == "}":
            depth -= 1
        if kind == "name":
            if value == "__derivatives":
                emit("has_derivatives")
            elif (
                following == "="
                and previous not in {".", ":"}
                and (
                    value in PRESENTATION_FIELDS
                    or (value in METADATA_FIELDS and depth <= 1)
                )
            ):
                # Skip the printed value: one literal or one balanced table.
                skip = index + 2
                if after == ("op", "{"):
                    skip = _matching(tokens, index + 2)
                elif after == ("op", "-"):
                    skip += 1
                advance = skip - index + 1
            elif value == "tokens":
                pass
            elif following == "=" and previous not in {".", ":"} and (
                after == ("name", "function") or after == ("op", "{")
            ):
                # ``local hits = {}`` is a variable, not a declared hook.
                if previous != "local":
                    emit(f"hook:{value}")
                advance = 2
            elif value == "function" and after[0] == "op" and after[1] in {".", ":"}:
                # ``function card.on_play(...)``
                name = tokens[index + 3][1] if index + 3 < len(tokens) else ""
                emit(f"hook:{name}")
                advance = 4
            elif value == "ctx" and following == ":" and after[0] == "name":
                emit(f"ctx:{after[1]}")
                advance = 3
            elif following == "." and after[0] == "name" and previous not in {".", ":"}:
                # Dotted access. Library calls keep the chain; fields on local
                # values keep only the field so variable names carry no signal.
                chain = [value]
                cursor = index + 1
                while (
                    cursor + 1 < len(tokens)
                    and tokens[cursor] == ("op", ".")
                    and tokens[cursor + 1][0] == "name"
                ):
                    chain.append(tokens[cursor + 1][1])
                    cursor += 2
                called = cursor < len(tokens) and tokens[cursor] == ("op", "(")
                if called and chain[0] in _LIBRARY_ROOTS:
                    emit("lib:" + ".".join(chain[1:] if chain[0] == "cardlib" else chain))
                elif called and chain[0] not in _ROLES:
                    emit_resolved(chain[0])
                else:
                    if chain[0] in _ROLES:
                        emit(chain[0])
                    else:
                        emit_resolved(chain[0])
                    for field in chain[1:]:
                        if field != "tokens":
                            emit(f"field:{field}")
                advance = cursor - index
            elif following == "=" and previous not in {".", ":"} and tokens[index - 1][1] in {"{", ","}:
                emit(f"key:{value}")
                advance = 2
            elif value in _CONTROL or value in _ROLES:
                emit(value)
            elif value in _SILENT:
                pass
            else:
                # Anything else is a helper call or an unresolved name: no token.
                emit_resolved(value)
        elif kind == "number":
            number = float(int(value, 16)) if value[:2].lower() == "0x" else float(value)
            if output and output[-1][0] == "-" and tokens[index - 2][1] in _UNARY_CONTEXT:
                output.pop()
                number = -number
            output.append(_number(number))
        elif kind == "string":
            text = _string_value(value)
            if text == card_id:
                emit("<self_card>")
            elif text in definitions:
                references.append((len(output), text))
                output.extend(_referenced_card(definitions[text]))
            elif _IDENTIFIER_STRING.fullmatch(text):
                emit(f"str:{text}")
        elif (
            kind == "op"
            and value == "."
            and previous in {")", "]"}
            and tokens[index + 1][0] == "name"
            and after != ("op", "(")
        ):
            # Field of a call result: ``ctx:entity(hero).armor``.
            emit(f"field:{tokens[index + 1][1]}")
            advance = 2
        elif kind == "op" and value in _OPERATORS:
            emit(value)
        previous = tokens[index + advance - 1][1] if advance else value
        index += advance
    return output, references


_TIGHT_BEFORE = frozenset({",", ")", "]", ".", ":", ";"})
_TIGHT_AFTER = frozenset({"(", "[", ".", ":", "#"})


def card_source(source: str, card_id: str, known_cards: frozenset[str]) -> str:
    """The code that implements one card, without names, text or comments.

    This is what a pretrained code model is given: the same scope the effect
    program is extracted from, as Lua. Presentation fields are removed so the
    result describes behaviour only, in line with the extracted programs.
    """
    tokens = _card_scope(_lex(source), card_id, known_cards)
    kept: list[tuple[str, str]] = []
    index = 0
    while index < len(tokens):
        kind, value = tokens[index]
        following = tokens[index + 1][1] if index + 1 < len(tokens) else ""
        previous = tokens[index - 1][1] if index else ""
        if (
            kind == "name"
            and value in PRESENTATION_FIELDS
            and following == "="
            and previous not in {".", ":"}
        ):
            index += 2
            if index < len(tokens) and tokens[index] == ("op", "{"):
                index = _matching(tokens, index) + 1
            else:
                index = _expression_end(tokens, index)
            if index < len(tokens) and tokens[index] == ("op", ","):
                index += 1
            continue
        kept.append((kind, value))
        index += 1
    parts: list[str] = []
    for kind, value in kept:
        if value == "__derivatives":
            continue
        if parts and not (
            (kind == "op" and value in _TIGHT_BEFORE) or parts[-1] in _TIGHT_AFTER
        ):
            parts.append(" ")
        parts.append(value)
    return "".join(parts)


def extract_cards(
    entries: dict[str, dict[str, Any]],
) -> dict[str, tuple[list[EffectToken], list[tuple[int, str]]]]:
    """Program and card references of every catalog card."""
    definitions = {card_id: entry["definition"] for card_id, entry in entries.items()}
    return {
        card_id: effect_program_with_references(
            str(entry.get("lua_source") or ""), card_id, definitions
        )
        for card_id, entry in entries.items()
    }


def card_programs(entries: dict[str, dict[str, Any]]) -> dict[str, list[EffectToken]]:
    return {card_id: program for card_id, (program, _) in extract_cards(entries).items()}


def keyword_effects(
    data: str | Path, keywords: Iterable[str]
) -> tuple[tuple[str, tuple[tuple[str, float, float], ...]], ...]:
    """Programs of keyword modules, in a form a model configuration can store.

    The card catalog exposes card modules only, so keyword modules are read
    from the data directory once, when a model is first created.
    """
    directory = Path(data) / "keywords"
    output = []
    for keyword in keywords:
        path = directory / f"{keyword}.lua"
        if not path.exists():
            raise ValueError(f"keyword module missing: {path}")
        program = module_program(path.read_text(encoding="utf-8"))
        output.append((keyword, tuple((word, *numbers) for word, numbers in program)))
    return tuple(output)


def vocabulary(
    programs: Iterable[list[EffectToken]], *, minimum_programs: int = 2
) -> tuple[str, ...]:
    """Engine primitives, plus other words shared by several programs.

    Engine and library calls (``ctx:``, ``lib:``) are a fixed API and are always
    kept, however few modules use them. Everything else is a name chosen by a
    script author: one used by a single module would act as that card's
    private identifier, so it maps to ``<unk>``.
    """
    counts: Counter[str] = Counter()
    for program in programs:
        counts.update({word for word, _ in program})
    words = sorted(
        word
        for word, count in counts.items()
        if (count >= minimum_programs or word.startswith(("ctx:", "lib:")))
        and word not in {"<pad>", "<unk>", "<number>"}
    )
    return ("<pad>", "<unk>", "<number>", *words)
