"""How does a study's model do against a language model, stage by stage?

    python -m hearth_env.training.llm_eval --run-dir runs/study-x \
        --output runs/llm-eval-x --iterations 0 100 400 --model gpt-6.1-terra

Each stage is a snapshot of the run, playing its most probable action against
a seat that asks the language model at every decision with a choice (see
``llm_player``). Every stage plays the same matches with the same seeds: a few
groups from each evaluation panel of the run, evenly spaced, each a group of
four games (both deck assignments, both seats). Nothing is trained.

The language model's answers are kept under the output directory, so an
interrupted stage continues where it stopped, and a stage that is already
written is not played again.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from hearth_env import HearthEnv

from .adaptive import evaluate
from .rollout import ParallelCollector


def usage(directory: Path) -> dict[str, dict[str, float]]:
    """What each stage asked of the language model so far, from its log."""
    totals: dict[str, dict[str, float]] = {}
    for path in sorted((directory / "log").glob("*.jsonl")):
        for line in path.read_text().splitlines():
            entry = json.loads(line)
            stage = totals.setdefault(entry.get("tag", ""), {})
            if entry.get("forced"):
                kind = "forced"
            elif "error" in entry:
                kind = "errors"
            else:
                kind = "cached" if entry["cached"] else "calls"
            stage[kind] = stage.get(kind, 0) + 1
            if kind == "errors" and "rate_limited" in entry["error"]:
                stage["rate_limited"] = stage.get("rate_limited", 0) + 1
            if kind == "calls":
                stage["seconds"] = stage.get("seconds", 0.0) + entry["elapsed"]
                for name, value in entry["usage"].items():
                    if isinstance(value, (int, float)):
                        stage[name] = stage.get(name, 0) + value
    return totals


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--run-dir", required=True, help="a study run with snapshots")
    parser.add_argument("--output", required=True)
    parser.add_argument("--iterations", type=int, nargs="+", required=True)
    parser.add_argument("--groups", type=int, default=6, help="groups of four games per panel")
    parser.add_argument("--panels", nargs="*", help="default: every panel of the run")
    parser.add_argument("--workers", type=int, default=10, help="games, and requests, at once")
    parser.add_argument("--model", required=True)
    parser.add_argument("--effort", default="medium")
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument(
        "--lookahead",
        action="store_true",
        help="the model looks ahead in the engine before it acts (see "
             "lookahead_eval); such a stage is written beside the plain one",
    )
    parser.add_argument("--candidates", type=int, default=12)
    parser.add_argument("--samples", type=int, default=1)
    args = parser.parse_args()

    run = Path(args.run_dir)
    arguments = json.loads((run / "manifest.json").read_text())["arguments"]
    matches = json.loads((run / "evaluation_matches.json").read_text())
    panels = args.panels or list(matches)
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    first = matches[panels[0]][0]
    env = HearthEnv(arguments["data"], first, history_limit=96)
    with ParallelCollector(
        arguments["data"],
        first,
        workers=args.workers,
        history_limit=96,
        failure_dir=output / "failures",
        max_failures=10**6,
    ) as collector:
        for iteration in args.iterations:
            tag = f"stage-{iteration:06d}" + ("-lookahead" if args.lookahead else "")
            path = output / f"{tag}.json"
            if path.exists():
                print(f"{tag} is already written", flush=True)
                continue
            checkpoint = run / "snapshots" / f"step-{iteration:06d}.pt"
            if not checkpoint.exists():
                raise FileNotFoundError(checkpoint)
            opponent = {
                "kind": "llm",
                "directory": str(output / "llm"),
                "model": args.model,
                "effort": args.effort,
                "timeout": args.timeout,
                "tag": tag,
            }
            policy = None
            if args.lookahead:
                # lookahead_eval's default: replies come from the board alone.
                policy = {
                    "lookahead": {
                        "candidates": args.candidates,
                        "samples": args.samples,
                        "margin": 0.0,
                        "reply": True,
                        "reply_from_hand": False,
                        "guess": False,
                    }
                }
            result = {
                "iteration": iteration,
                "checkpoint": str(checkpoint),
                "policy": policy,
                "panels": {},
            }
            for name in panels:
                chosen = [
                    matches[name][i * len(matches[name]) // args.groups]
                    for i in range(args.groups)
                ]
                seed = arguments["seed"] + 3 * 10**12 + list(matches).index(name) * 10**6
                started = time.monotonic()
                panel = evaluate(
                    collector,
                    env,
                    checkpoint,
                    chosen,
                    seed,
                    policy=policy,
                    opponent=opponent,
                    episode_path=output / "games" / f"{tag}-{name}.jsonl.gz",
                )
                panel["seconds"] = round(time.monotonic() - started, 1)
                result["panels"][name] = panel
                print(
                    f"{tag} {name:18} {panel['score']:.1%} "
                    f"({panel['wins']}/{panel['games']}, {panel['truncated']} unfinished) "
                    f"{panel['seconds']:.0f}s",
                    flush=True,
                )
                asked = usage(output / "llm").get(tag, {})
                if asked.get("rate_limited"):
                    # The games it broke off are not a result; keep the answers.
                    print(f"{tag}: the language model's allowance ran out", flush=True)
                    (output / f"{tag}.partial.json").write_text(json.dumps(result, indent=2))
                    raise SystemExit(2)
            result["language_model"] = usage(output / "llm").get(tag, {})
            path.write_text(json.dumps(result, indent=2))
            wins = sum(p["wins"] for p in result["panels"].values())
            games = sum(p["games"] for p in result["panels"].values())
            print(f"{tag} all panels {wins}/{games} {result['language_model']}", flush=True)


if __name__ == "__main__":
    main()
