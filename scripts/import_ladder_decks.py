"""Add curated 2016-2017 ladder and tournament decks of every class to the corpus.

The Frozen Throne corpus (import_frozen_throne_decks.py) is mostly tournament
line-ups, so a class is often one list brought by dozens of players: 72 of 80
Druid decks are Jade Druid, and three Rogue decks are not combo decks. This
importer widens each class with other archetypes from the same site.

    .venv/bin/python scripts/import_ladder_decks.py --cache /tmp/deck-pages

It reads the site's per-class deck listings between the release of Whispers of
the Old Gods and the announcement of Kobolds & Catacombs, when every published
card was at most a Frozen Throne card. A listed deck is taken when

- the site's staff posted it, under their own name or a known player's, or its
  title names a Legend rank or a tournament (lists that readers posted without
  either are of unknown quality);
- it is not a combo deck, which the "regular" training scope leaves out anyway;
- every card resolves to a card this repository runs, by the rules of the
  Frozen Throne importer;
- fewer than ``NEIGHBOURS`` decks of its class already in the corpus, or
  already taken, are within four replaced cards of it. Newer lists are
  considered first, so an archetype is represented by its latest versions.

Files already in the output directory are never changed or removed.
"""

from __future__ import annotations

import argparse
import html
import json
import re
import time
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import import_frozen_throne_decks as frozen_throne

SITE = "https://www.hearthstonetopdecks.com"
COLLECTION = "topdecks_ladder_2016_2017"
CLASSES = sorted(frozen_throne.HERO_POWERS)
# Whispers of the Old Gods was released on the first day; the next set was
# announced, and theorycrafted with, right after the last.
WINDOW = (datetime(2016, 4, 26), datetime(2017, 11, 2))
MAMMOTH = datetime(2017, 4, 6)
NEIGHBOURS = 3
STAFF = {"Evident", "Stonekeep"}
RANKED = re.compile(
    r"legend|#\s?\d+|\bhct\b|championship|tournament|playoffs|prelims|\btop[- ]\d+"
    r"|dreamhack|blizzcon|\bopen\b|\bcup\b|\bmajor\b|\bleague\b",
    re.IGNORECASE,
)
NOT_CONSTRUCTED = re.compile(
    r"arena|brawl|adventure|\bboss\b|heroic|beginner|budget|basic|recipe"
    r"|theorycraft|free to play|\bf2p\b|challenge",
    re.IGNORECASE,
)
COMBO = re.compile(r"combo|otk|malygos|mill\b|patron|worgen", re.IGNORECASE)
ROW = re.compile(
    r'<tr><td><a[^>]*href="(/decks/[^"]+)"[^>]*>.*?<span>(.*?)</span></a></td>'
    r'<td class="capitalize">(.*?)</td><td[^>]*>(.*?)</td><td[^>]*>(.*?)</td>'
    r"<td[^>]*>(.*?)</td><td[^>]*>(.*?)</td></tr>",
    re.DOTALL,
)


def text(value: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", value)).strip()


class Site:
    """Pages of the site, kept on disk when a cache directory is given."""

    def __init__(self, cache: Path | None, pause: float):
        self.cache = cache
        self.pause = pause
        if cache is not None:
            cache.mkdir(parents=True, exist_ok=True)

    def get(self, path: str) -> str:
        name = re.sub(r"[^a-z0-9]+", "_", path.lower()).strip("_") + ".html"
        kept = self.cache / name if self.cache is not None else None
        if kept is not None and kept.exists():
            return kept.read_text(encoding="utf-8")
        request = urllib.request.Request(
            # A few old addresses carry characters outside ASCII.
            SITE + quote(path, safe="/%"),
            headers={"User-Agent": "Mozilla/5.0 deck-list-reader"},
        )
        for attempt in range(4):
            try:
                with urllib.request.urlopen(request, timeout=40) as response:
                    page = response.read().decode("utf-8", "replace")
                break
            except (OSError, TimeoutError):
                if attempt == 3:
                    raise
                time.sleep(2 * (attempt + 1))
        time.sleep(self.pause)
        if kept is not None:
            kept.write_text(page, encoding="utf-8")
        return page


def listing(site: Site, card_class: str, number: int) -> tuple[list[dict[str, Any]], int]:
    """One page of a class's decks, newest first, and the number of pages."""
    path = f"/deck-category/deck-class/{card_class}/"
    page = site.get(path + (f"page/{number}/" if number > 1 else ""))
    rows = [
        {
            "url": link,
            "title": text(title),
            "format": text(deck_format),
            "type": text(kind),
            "author": text(author),
            # The staff file a known player's list under the player's page.
            "player": "/deck-category/player/" in author,
            "date": datetime.strptime(text(date), "%B %d, %Y"),
        }
        for link, title, deck_format, kind, _, author, date in ROW.findall(page)
    ]
    pages = [int(n) for n in re.findall(rf"{path}page/(\d+)/", page)]
    return rows, max(pages or [number])


def listed(site: Site, card_class: str) -> list[dict[str, Any]]:
    """Every listed deck of a class published inside the window."""
    _, last = listing(site, card_class, 1)

    def first_page_reaching(limit: datetime) -> int:
        low, high = 1, last
        while low < high:
            middle = (low + high) // 2
            rows, _ = listing(site, card_class, middle)
            if min(row["date"] for row in rows) <= limit:
                high = middle
            else:
                low = middle + 1
        return low

    rows: list[dict[str, Any]] = []
    for number in range(first_page_reaching(WINDOW[1]), first_page_reaching(WINDOW[0]) + 1):
        rows += listing(site, card_class, number)[0]
    return [row for row in rows if WINDOW[0] <= row["date"] <= WINDOW[1]]


def curated(row: dict[str, Any]) -> bool:
    title = row["title"]
    return (
        (row["author"] in STAFF or row["player"] or bool(RANKED.search(title)))
        and not NOT_CONSTRUCTED.search(title)
        and row["format"] in {"standard", "wild"}
    )


def strategy(row: dict[str, Any]) -> str:
    if COMBO.search(row["title"]) or COMBO.search(row["type"]):
        return "combo"
    return frozen_throne.infer_strategy(row["title"] + " " + row["type"])


def distance(one: Counter[str], two: Counter[str]) -> int:
    """Replaced cards between two lists, as the deck split measures it."""
    return max(sum(one.values()), sum(two.values())) - sum((one & two).values())


def source_counter(value: dict[str, Any]) -> Counter[str]:
    return Counter(
        {str(card["name"]).strip().casefold(): int(card["count"]) for card in value["source_cards"]}
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, default=Path("decks/frozen_throne"))
    parser.add_argument("--cache", type=Path, help="keep fetched pages here")
    parser.add_argument("--classes", nargs="*", default=CLASSES)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--pause", type=float, default=0.3, help="seconds after a request")
    args = parser.parse_args()

    root = Path(__file__).resolve().parents[1]
    output = root / args.output
    output.mkdir(parents=True, exist_ok=True)
    local_by_name = frozen_throne.local_cards_by_name(root)
    site = Site(args.cache, args.pause)

    existing = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(output.glob("*.json"))]
    known_sources = {value.get("source") for value in existing}
    corpus: dict[str, list[Counter[str]]] = {card_class: [] for card_class in CLASSES}
    for value in existing:
        if value.get("source_cards") and value.get("source_collection") != COLLECTION:
            corpus.setdefault(value["class"], []).append(source_counter(value))

    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        per_class = dict(
            zip(args.classes, executor.map(lambda c: listed(site, c), args.classes), strict=True)
        )
        candidates = [
            (card_class, row)
            for card_class in args.classes
            for row in per_class[card_class]
            if curated(row) and strategy(row) != "combo"
        ]
        pages = list(executor.map(lambda item: site.get(item[1]["url"]), candidates))

    report: dict[str, Counter[str]] = {card_class: Counter() for card_class in args.classes}
    for card_class in args.classes:
        report[card_class]["listed"] = len(per_class[card_class])
    unknown: Counter[str] = Counter()
    # Newest first, so the latest version of a list is the one that is kept.
    order = sorted(range(len(candidates)), key=lambda i: candidates[i][1]["date"], reverse=True)
    for index in order:
        (card_class, row), page = candidates[index], pages[index]
        tally = report[card_class]
        tally["curated"] += 1
        url = SITE + row["url"]
        slug = frozen_throne.slug_from_url(url)
        destination = output / f"{slug}.json"
        source_cards = frozen_throne.page_cards(page)
        if url in known_sources or destination.exists():
            tally["already here"] += 1
            continue
        if sum(count for _, count in source_cards) != 30:
            tally["not 30 cards"] += 1
            continue
        try:
            if frozen_throne.card_class(page) != card_class:
                raise ValueError("listed under another class")
            cards, replacements = frozen_throne.runnable_cards(
                source_cards, card_class, local_by_name, slug
            )
        except ValueError as error:
            tally["card not runnable"] += 1
            missing = re.search(r"replacement for '(.*?)'", str(error))
            if missing:
                unknown[missing.group(1)] += 1
            continue
        counter = Counter({name.strip().casefold(): count for name, count in source_cards})
        near = sum(1 for other in corpus[card_class] if distance(counter, other) <= 4)
        if near >= NEIGHBOURS:
            tally["archetype already covered"] += 1
            continue
        corpus[card_class].append(counter)
        tally["written"] += 1
        title = row["title"]
        value = {
            "name": f"Ladder {row['date']:%Y-%m}: {title}",
            "class": card_class,
            "hero_power": frozen_throne.HERO_POWERS[card_class],
            "format": "wild_through_icecrown",
            "source_format": (
                "wild"
                if row["format"] == "wild"
                else "year_of_the_mammoth_standard"
                if row["date"] >= MAMMOTH
                else "year_of_the_kraken_standard"
            ),
            "era_cutoff": "ICECROWN",
            "archetype": frozen_throne.infer_archetype(title + " " + row["type"]),
            "strategy": strategy(row),
            "bc_eligible": frozen_throne.simple_bot_candidate(title),
            "source": url,
            "source_collection": COLLECTION,
            "source_name": title,
            "source_published": f"{row['date']:%Y-%m-%d}",
            "source_cards": [{"name": name, "count": count} for name, count in source_cards],
            "adapted": bool(replacements),
            "adaptation_ratio": len(replacements) / 30,
            "substitutions": replacements,
            "cards": cards,
        }
        destination.write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    for card_class in args.classes:
        print(card_class, dict(report[card_class]))
    if unknown:
        print("cards that kept a deck out:", unknown.most_common(30))


if __name__ == "__main__":
    main()
