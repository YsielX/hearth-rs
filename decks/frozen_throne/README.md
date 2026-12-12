# Frozen Throne deck corpus

This directory contains 354 runnable deck records sourced from the 2017 Knights
of the Frozen Throne period, covering all nine contemporary classes. Together
with `decks/quest_rogue.json`, the default RL pool contains 355 decks. The
importer reads all 356 links exposed by the two source indexes; two old pages no
longer expose a complete 30-card list and are reported as skipped.

The sources are the [Knights of the Frozen Throne deck-list index][kft] and the
[2017 HCT Americas Summer Playoffs deck lists][hct]. The broader archetype
selection was checked against [Vicious Syndicate Data Reaper Report #59][vs].

Each JSON file deliberately separates two representations:

- `source_cards` is the published 30-card list by card name and count.
- `cards` is the list of IDs that this repository can execute today.
- `substitutions` records every difference between them; `adapted` and
  `adaptation_ratio` summarize that difference.

Most published Standard lists use Basic/Classic cards whose Lua implementations
are not yet present in this repository. The importer therefore makes explicit,
class-legal substitutions from any set through Frozen Throne, including sets
that had rotated to Wild by 2017. `source_format` describes the historical list;
`format` describes the runnable adaptation. These adaptations are not presented
as historically exact deck lists. Once a missing card is implemented, removing
its entry from `SUBSTITUTIONS` and rerunning the importer automatically restores
the original card.

`bc_eligible` is intentionally conservative about strategy. Only explicitly
recognizable, relatively direct aggro/midrange/tempo decks feed demonstrations
from the simple heuristic bot. Combo, quest and control lists still participate
in DMC self-play and evaluation, where the learned policy can discover their
sequencing without treating weak heuristic play as expert data.

## Ladder and tournament decks of 2016-2017

The 354 records above are mostly tournament line-ups, so a class is often one
list that dozens of players brought: 72 of the 80 Druid decks are Jade Druid,
58 of 72 Priest decks are Highlander Priest, and only three Rogue decks are not
combo decks. `scripts/import_ladder_decks.py` adds 1,698 records
(`source_collection: topdecks_ladder_2016_2017`) from the same site's per-class
deck listings, published between the release of Whispers of the Old Gods
(2016-04-26) and the announcement of Kobolds & Catacombs (2017-11-02), when
every published card was at most a Frozen Throne card. A listed deck was taken
when the site's staff posted it (under their own name or a known player's) or
its title names a Legend rank or a tournament; when it is not a combo deck;
when every card is one this repository runs (none needed a substitution); and
when fewer than three decks of its class already present were within four
replaced cards of it, newest lists first. Every added deck was played through
one game by the heuristic bot.

| Class | Decks before | Decks now | Non-combo archetypes before | now |
|---|---:|---:|---:|---:|
| Druid | 80 | 263 | 7 | 108 |
| Hunter | 11 | 184 | 8 | 113 |
| Mage | 26 | 232 | 8 | 121 |
| Paladin | 47 | 257 | 13 | 131 |
| Priest | 72 | 275 | 8 | 153 |
| Rogue | 13 | 119 | 3 | 79 |
| Shaman | 25 | 273 | 7 | 144 |
| Warlock | 32 | 212 | 13 | 119 |
| Warrior | 48 | 237 | 10 | 108 |

An archetype is a set of lists joined by steps of at most four replaced cards,
the rule of the training deck split. The decks use 1,016 different cards (498
before). The site has been redesigned since the first import: its Frozen Throne
index no longer lists every deck, so `import_frozen_throne_decks.py` is kept
for its card rules and should not be rerun to regenerate the first 354 records.

```bash
.venv/bin/python scripts/import_ladder_decks.py --cache /tmp/deck-pages
```

Regenerate the first 354 records from the source pages (see the note above) with:

```bash
.venv/bin/python scripts/import_frozen_throne_decks.py
```

[kft]: https://www.hearthstonetopdecks.com/knights-of-the-frozen-throne-deck-lists/
[hct]: https://www.hearthstonetopdecks.com/hct-americas-summer-playoffs-2017-deck-lists/
[vs]: https://www.vicioussyndicate.com/vs-data-reaper-report-59/
