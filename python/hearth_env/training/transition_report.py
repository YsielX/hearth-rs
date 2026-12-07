"""Table of the runs in a directory written by ``transition_fit``.

Each number is the share of the effect change a run explains when cards are
played, ``1 - error / change``, averaged over its last evaluations because
single evaluations of held-out cards are noisy. Running jobs are included
with the steps they have reached.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

COLUMNS = (
    ("seen/seen_play", "trained"),
    ("held_out/seen_play", "trained*"),
    ("held_out/held_play", "held-out"),
)


def curve(run: Path) -> list[dict]:
    path = run / "curve.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def explained(records: list[dict], key: str) -> float:
    error = sum(record["effect"][key][0] for record in records)
    change = sum(record["effect"][key][1] for record in records)
    return 1 - error / change if change else float("nan")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("directory")
    parser.add_argument("--last", type=int, default=4, help="Evaluations to average")
    args = parser.parse_args()
    rows = []
    for run in sorted(Path(args.directory).iterdir()):
        records = curve(run)
        # Curves written before the effect column existed cannot be compared.
        if len(records) < 2 or "effect" not in records[-1]:
            continue
        tail = records[1:][-args.last :]
        rows.append(
            (
                run.name,
                records[-1]["step"],
                records[-1]["minutes"],
                (run / "result.json").exists(),
                [explained(tail, key) for key, _ in COLUMNS],
            )
        )
    if not rows:
        raise SystemExit("no runs with evaluations yet")
    width = max(len(row[0]) for row in rows)
    print(
        f"{'run':{width}s} {'steps':>8s} {'minutes':>8s}  "
        + " ".join(f"{label:>9s}" for _, label in COLUMNS)
    )
    for name, step, minutes, finished, values in rows:
        print(
            f"{name:{width}s} {step:8d} {minutes:8.1f}{' ' if finished else '~'} "
            + " ".join(f"{value:9.1%}" for value in values)
        )
    print(
        "\ntrained: cards seen in training, new games; trained*: the same in games "
        "that also contain held-out cards;\nheld-out: cards never seen. ~ still running."
    )


if __name__ == "__main__":
    main()
