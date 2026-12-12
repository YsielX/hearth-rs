"""Does looking ahead in the engine make a trained model play better?

    python -m hearth_env.training.lookahead_eval --run-dir runs/study-x \
        --output runs/lookahead-x --workers 30

Plays a study's four evaluation panels twice with the same checkpoint, the
same matches and the same seeds: once as the study does (the model's most
probable action) and once with ``LookaheadPolicy``. Nothing is trained. The
plain arm repeats the study's own evaluation and should reproduce its numbers.

Every panel match is a group of four games (both deck assignments, both
seats). The difference between the arms is taken group by group and its
interval comes from resampling groups, so the two arms are compared on the
same games rather than as two independent samples.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from hearth_env import HearthEnv

from .adaptive import evaluate
from .rollout import ParallelCollector
from .study_report import paired_difference


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--run-dir", required=True, help="a study run with evaluation_matches.json")
    parser.add_argument("--checkpoint", help="default: the run's latest.pt")
    parser.add_argument("--output", required=True, help="directory for results.json")
    parser.add_argument("--workers", type=int, default=30)
    parser.add_argument("--panels", nargs="*", help="default: every panel of the run")
    parser.add_argument("--candidates", type=int, default=12)
    parser.add_argument("--samples", type=int, default=1)
    parser.add_argument("--margin", type=float, default=0.0)
    parser.add_argument(
        "--no-reply",
        action="store_true",
        help="stop each line where the model would end its own turn",
    )
    parser.add_argument(
        "--reply-from-hand",
        action="store_true",
        help="let the opponent of each line play the hand it was dealt there",
    )
    parser.add_argument(
        "--guess",
        action="store_true",
        help="deal each line the hand and Secrets the model guesses, not a random deal",
    )
    parser.add_argument("--skip-plain", action="store_true")
    parser.add_argument(
        "--save-games",
        action="store_true",
        help="write every game of every arm under the output directory",
    )
    args = parser.parse_args()

    run = Path(args.run_dir)
    checkpoint = Path(args.checkpoint) if args.checkpoint else run / "latest.pt"
    arguments = json.loads((run / "manifest.json").read_text())["arguments"]
    matches = json.loads((run / "evaluation_matches.json").read_text())
    panels = args.panels or list(matches)
    lookahead = {
        "candidates": args.candidates,
        "samples": args.samples,
        "margin": args.margin,
        "reply": not args.no_reply,
        "reply_from_hand": args.reply_from_hand,
        "guess": args.guess,
    }
    arms = {} if args.skip_plain else {"plain": None}
    arms["lookahead"] = {"lookahead": lookahead}

    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    first = matches[panels[0]][0]
    env = HearthEnv(arguments["data"], first, history_limit=96)
    results = {
        "run_dir": str(run),
        "checkpoint": str(checkpoint),
        "lookahead": lookahead,
        "panels": {},
    }
    with ParallelCollector(
        arguments["data"],
        first,
        workers=args.workers,
        history_limit=96,
        failure_dir=output / "failures",
    ) as collector:
        for name in panels:
            # The study's seed for this panel, so the plain arm repeats it.
            seed = arguments["seed"] + 10**12 + list(matches).index(name) * 10**6
            panel = {}
            for arm, policy in arms.items():
                started = time.monotonic()
                panel[arm] = evaluate(
                    collector,
                    env,
                    checkpoint,
                    matches[name],
                    seed,
                    policy=policy,
                    episode_path=output / "games" / f"{name}-{arm}.jsonl.gz"
                    if args.save_games
                    else None,
                )
                panel[arm]["seconds"] = round(time.monotonic() - started, 1)
                print(
                    f"{name:18} {arm:10} {panel[arm]['score']:.1%} "
                    f"({panel[arm]['wins']}/{panel[arm]['games']}) "
                    f"{panel[arm]['seconds']:.0f}s",
                    flush=True,
                )
            results["panels"][name] = panel
            (output / "results.json").write_text(json.dumps(results, indent=2))

    if "plain" in arms:
        plain, other = [], []
        for name in [*panels, "all panels"]:
            if name in results["panels"]:
                a = results["panels"][name]["plain"]["pair_scores"]
                b = results["panels"][name]["lookahead"]["pair_scores"]
                plain += a
                other += b
            else:
                a, b = plain, other
            gain = paired_difference(b, a)
            results.setdefault("difference", {})[name] = gain
            low, high = gain["ci95"]
            print(f"{name:18} difference {gain['difference']:+.1%} [{low:+.1%}, {high:+.1%}]")
        (output / "results.json").write_text(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
