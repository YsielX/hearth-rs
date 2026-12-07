"""Resumable, paired matches between two Codex decision models (no training).

Prepare: python -m hearth_env.training.model_duel prepare --run-dir runs/model-duel
Probe:   python -m hearth_env.training.model_duel probe --run-dir runs/model-duel
Run:     python -m hearth_env.training.model_duel run --run-dir runs/model-duel
Report:  python -m hearth_env.training.model_duel report --run-dir runs/model-duel

Uses the existing ChatGPT login. No API keys, tools, heuristic fallbacks, or
opponent private information are passed to the decision model. STOP in the run
directory stops at a decision boundary. Re-running replays cached decisions.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import fcntl
import hashlib
import json
import os
from pathlib import Path
import random
import signal
import subprocess
import threading
import time

from hearth_env import HearthEnv
from hearth_env._native import teacher_system_prompt, validate_expert_label_json
from .decks import Deck, match_config


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(path)


def read_json(path):
    return json.loads(Path(path).read_text())


def instructions():
    return teacher_system_prompt() + (
        "\nMaximize the viewing player's chance of winning this complete game. "
        "Never choose disabled_actions. Use no tools, files, web, or other agents. "
        "Only the supplied game data is available. Return request_id and action_index "
        "only, following the output schema; omit reasons and alternative actions."
    )


def allowed_actions(request):
    position = request["position"]
    disabled = set(position.get("disabled_actions", []))
    return [a["index"] for a in position["legal_actions"] if a["index"] not in disabled]


def validate(request, answer):
    try:
        label = json.loads(validate_expert_label_json(canonical(request), canonical(answer)))
    except (ValueError, RuntimeError) as error:
        raise ValueError("invalid_decision_label") from error
    if label["action_index"] not in allowed_actions(request):
        raise ValueError("disabled_action")
    return label["action_index"]


class DecisionFailure(RuntimeError):
    pass


def parse_events(stdout):
    usage, complete, tool_used = {}, False, False
    response_id = None
    errors = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "thread.started":
            response_id = event.get("thread_id")
        if event.get("type") == "turn.completed":
            usage = event.get("usage", {})
            complete = True
        if event.get("type") in {"error", "turn.failed"}:
            errors.append(canonical(event).lower())
        if event.get("type") == "item.completed" and event.get("item", {}).get("type") in {
            "command_execution", "mcp_tool_call", "web_search", "file_change", "collab_tool_call"
        }:
            tool_used = True
    return usage, complete, tool_used, response_id, " ".join(errors)


class CodexDecider:
    def __init__(self, model, effort, timeout=240):
        self.model, self.effort, self.timeout = model, effort, timeout

    def choose(self, request, directory):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        identity = digest([request, self.model, self.effort, instructions()])
        cached = directory / "decision.json"
        if cached.exists():
            result = read_json(cached)
            if result["identity"] != identity:
                raise ValueError("cached_decision_identity_changed")
            validate(request, result["answer"])
            return result
        allowed = allowed_actions(request)
        if not allowed:
            raise ValueError("no_supported_actions")
        if len(allowed) == 1:
            result = {"identity": identity, "model": self.model, "effort": self.effort,
                      "forced": True, "answer": {"request_id": request["request_id"],
                      "action_index": allowed[0]}, "elapsed_seconds": 0, "usage": {}}
            write_json(cached, result)
            return result
        schema = {"type": "object", "additionalProperties": False,
                  "properties": {"request_id": {"type": "string", "enum": [request["request_id"]]},
                                 "action_index": {"type": "integer", "enum": allowed}},
                  "required": ["request_id", "action_index"]}
        write_json(directory / "request.json", request)
        write_json(directory / "schema.json", schema)
        workspace = directory / "empty-workspace"
        workspace.mkdir(exist_ok=True)
        # A failed call is never replaced by an engine/bot choice. Up to two
        # attempts per invocation; every attempt remains in the audit trail.
        for retry in range(2):
            attempt = directory / f"attempt-{len(list(directory.glob('attempt-*'))):03d}"
            attempt.mkdir()
            answer_path = (attempt / "answer.json").resolve()
            command = ["codex", "exec", "--ephemeral", "--ignore-user-config",
                       "--skip-git-repo-check", "--sandbox", "read-only", "--cd",
                       str(workspace.resolve()), "--model", self.model, "--color", "never",
                       "--json", "--output-schema", str((directory / "schema.json").resolve()),
                       "--output-last-message", str(answer_path),
                       "-c", f'model_reasoning_effort="{self.effort}"',
                       "-c", "developer_instructions=" + json.dumps(instructions()), "-"]
            process_env = dict(os.environ)
            process_env.pop("CODEX_API_KEY", None)
            process_env.pop("OPENAI_API_KEY", None)
            process_env["RUST_LOG"] = "error"
            started = time.monotonic()
            stdout, stderr, timed_out = "", "", False
            with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, env=process_env,
                                  start_new_session=True) as process:
                try:
                    stdout, stderr = process.communicate(canonical(request), timeout=self.timeout)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    os.killpg(process.pid, signal.SIGTERM)
                    try:
                        stdout, stderr = process.communicate(timeout=3)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        stdout, stderr = process.communicate()
            usage, complete, used_tools, response_id, errors = parse_events(stdout)
            failure_text = (errors + " " + stderr + " " + stdout).lower()
            category = None
            if timed_out:
                category = "timeout"
            elif used_tools:
                category = "tools_used"
            elif process.returncode or not complete or not answer_path.exists():
                if any(s in failure_text for s in ("usage limit", "rate limit", "quota", "429")):
                    category = "rate_limited"
                elif any(s in failure_text for s in ("not supported", "model not found", "invalid model")):
                    category = "model_unavailable"
                else:
                    category = "transport_failed"
            answer = None
            if category is None:
                try:
                    answer = read_json(answer_path)
                    validate(request, answer)
                except (ValueError, KeyError, TypeError):
                    category = "invalid_answer"
            # Raw subprocess output is local-only; no credentials are included
            # in commands or prompts. Keep it for failures and model auditing.
            (attempt / "events.jsonl").write_text(stdout)
            (attempt / "stderr.txt").write_text(stderr)
            result = {"identity": identity, "model": self.model, "effort": self.effort,
                      "forced": False, "answer": answer, "usage": usage,
                      "elapsed_seconds": time.monotonic() - started,
                      "response_id": response_id, "error": category}
            write_json(attempt / "call.json", result)
            if category is None:
                write_json(cached, result)
                return result
            if category in {"rate_limited", "model_unavailable", "tools_used"} or retry == 1:
                raise DecisionFailure(category)
            time.sleep(2)
        raise AssertionError("unreachable")


def paired_jobs(one, two, group, seed):
    jobs = []
    for swap in (False, True):
        decks = (two, one) if swap else (one, two)
        for a_seat in (0, 1):
            jobs.append({"id": group * 4 + len(jobs), "group": group, "seed": seed,
                         "a_seat": a_seat, "deck_names": [d.name for d in decks],
                         "match_config": match_config(*decks)})
    return jobs


def prepare(args, root):
    path = root / "manifest.json"
    if path.exists():
        raise ValueError("run already prepared; choose a new directory or use run/report")
    if args.games < 4 or args.games % 4:
        raise ValueError("games must be a positive multiple of four")
    unique = {}
    for path in sorted(Path(args.decks).glob("*.json")):
        deck = Deck.from_file(path)
        key = digest([deck.card_class, sorted(deck.cards), deck.hero_power])
        unique.setdefault(key, deck)
    decks = list(unique.values())
    rng, jobs = random.Random(args.seed), []
    for group in range(args.games // 4):
        one, two = rng.sample(decks, 2)
        jobs.extend(paired_jobs(one, two, group, args.seed + group))
    env = HearthEnv(args.data, jobs[0]["match_config"], seed=args.seed,
                    max_steps=args.max_steps, history_limit=None)
    for job in jobs:
        env.reset(seed=job["seed"], match_config=job["match_config"])
    manifest = {"version": 1, "model_a": args.model_a, "model_b": args.model_b,
                "effort_a": args.effort_a, "effort_b": args.effort_b,
                "seed": args.seed, "data": str(Path(args.data).resolve()),
                "max_steps": args.max_steps, "history_limit": None,
                "engine_build": env.engine_build, "pack_hash": env.pack_hash,
                "prompt": instructions(), "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                "games": jobs, "unique_deck_pool": len(decks),
                "protocol": "10 random deck pairs by default; four-way deck/seat crossover; no concession; "
                "single legal action bypasses both models; incomplete games are not losses/draws; "
                "independent stateless model requests; full viewer-visible history; no tools or fallback"}
    write_json(root / "manifest.json", manifest)
    print(canonical({"prepared_games": len(jobs), "deck_pool": len(decks), "run_dir": str(root)}), flush=True)


def new_env(manifest, job):
    env = HearthEnv(manifest["data"], job["match_config"], seed=job["seed"],
                    max_steps=manifest["max_steps"], history_limit=manifest["history_limit"])
    if (env.engine_build, env.pack_hash) != (manifest["engine_build"], manifest["pack_hash"]):
        raise ValueError("engine_or_card_pack_changed")
    return env


def deciders(manifest, timeout):
    return [CodexDecider(manifest[f"model_{p}"], manifest[f"effort_{p}"], timeout) for p in ("a", "b")]


def play_game(root, manifest, job, timeout, stop):
    directory = root / "games" / f"{job['id']:03d}"
    directory.mkdir(parents=True, exist_ok=True)
    result_path = directory / "result.json"
    if result_path.exists() and read_json(result_path)["status"] in {"complete", "truncated"}:
        return read_json(result_path)
    result = {**job, "status": "incomplete", "steps": 0, "error": None}
    env = None
    try:
        env = new_env(manifest, job)
        clients = deciders(manifest, timeout)
        while env.decision is not None:
            if stop.is_set() or (root / "STOP").exists():
                raise DecisionFailure("stopped")
            decision = env.decision
            seat = decision["actor_seat"]
            index = 0 if seat == job["a_seat"] else 1
            request = env.teacher_request(allow_concede=False)
            response = clients[index].choose(request, directory / "decisions" / f"{result['steps']:04d}")
            action = validate(request, response["answer"])
            transition = env.step(action)
            result["steps"] += 1
            write_json(directory / "progress.json", {"steps": result["steps"], "actor_seat": seat,
                       "turn": decision["observation"]["turn"], "model": clients[index].model})
        result.update(status="complete" if transition["terminated"] else "truncated",
                      rewards=transition["rewards"], outcome=transition.get("outcome"),
                      a_score=(transition["rewards"][job["a_seat"]] + 1) / 2
                      if transition["terminated"] else None)
    except DecisionFailure as error:
        result["error"] = str(error)
        if str(error) in {"rate_limited", "model_unavailable", "transport_failed", "tools_used"}:
            stop.set()
    except Exception as error:
        result["error"] = type(error).__name__ + ": " + str(error)
        stop.set()
    if env is not None:
        write_json(directory / "replay.json", env.replay())
    write_json(result_path, result)
    print(canonical({k: result.get(k) for k in ("id", "status", "steps", "a_score", "error")}), flush=True)
    return result


def summarize(manifest, results):
    complete = [r for r in results if r["status"] == "complete"]
    scores = [r["a_score"] for r in complete]
    groups = defaultdict(list)
    for r in complete:
        groups[r["group"]].append(r["a_score"])
    paired = [sum(v) / 4 for v in groups.values() if len(v) == 4]
    ci = None
    if len(paired) >= 2:
        rng = random.Random(0)
        boot = sorted(sum(rng.choices(paired, k=len(paired))) / len(paired) for _ in range(10000))
        ci = [boot[249], boot[9749]]
    return {"model_a": manifest["model_a"], "model_b": manifest["model_b"],
            "planned_games": len(manifest["games"]), "completed_games": len(complete),
            "a_wins": scores.count(1), "b_wins": scores.count(0), "draws": scores.count(0.5),
            "a_win_rate": scores.count(1) / len(scores) if scores else None,
            "a_score": sum(scores) / len(scores) if scores else None,
            "complete_groups": len(paired), "paired_a_score": sum(paired) / len(paired) if paired else None,
            "paired_a_score_ci95": ci, "incomplete_games": [r["id"] for r in results if r["status"] != "complete"],
            "interpretation": "Exploratory head-to-head, conditional on sampled decks and seeds. "
            "CI resamples complete four-game groups, not independent individual games. "
            "Incomplete games excluded, never scored as losses. Latency includes Codex process startup."}


def report(root, manifest):
    results = [read_json(p) for p in sorted((root / "games").glob("*/result.json"))]
    summary = summarize(manifest, results)
    summary["not_started_games"] = sorted({j["id"] for j in manifest["games"]} - {r["id"] for r in results})
    calls = defaultdict(list)
    for path in (root / "games").glob("*/decisions/*/attempt-*/call.json"):
        row = read_json(path)
        calls[row["model"]].append(row)
    providers = {}
    for name, rows in calls.items():
        tokens = Counter()
        for row in rows:
            for key, value in row.get("usage", {}).items():
                if isinstance(value, (int, float)):
                    tokens[key] += value
        latencies = sorted(r["elapsed_seconds"] for r in rows)
        providers[name] = {"calls": len(rows), "failed_calls": sum(bool(r["error"]) for r in rows),
                           "usage": dict(tokens), "mean_seconds": sum(latencies) / len(latencies),
                           "p50_seconds": latencies[len(latencies) // 2],
                           "p95_seconds": latencies[min(len(latencies) - 1, int(len(latencies) * .95))]}
    summary["providers"] = providers
    summary["all_games_complete"] = summary["completed_games"] == summary["planned_games"]
    write_json(root / "summary.json", summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "probe", "run", "report"))
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--data", default="data")
    parser.add_argument("--decks", default="decks/frozen_throne")
    parser.add_argument("--games", type=int, default=40)
    parser.add_argument("--seed", type=int, default=20261108)
    parser.add_argument("--model-a", default="gpt-6.1-terra")
    parser.add_argument("--model-b", default="gpt-6-luna")
    parser.add_argument("--effort-a", default="medium")
    parser.add_argument("--effort-b", default="medium")
    parser.add_argument("--max-steps", type=int, default=1000)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=240)
    args = parser.parse_args()
    root = Path(args.run_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    if args.workers < 1 or args.timeout <= 0:
        parser.error("workers and timeout must be positive")
    with (root / "run.lock").open("w") as lock:
        if args.command != "report":
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.command == "prepare":
            prepare(args, root)
            return
        manifest = read_json(root / "manifest.json")
        if args.command == "report":
            print(canonical(report(root, manifest)))
            return
        if manifest["prompt"] != instructions():
            raise ValueError("prompt changed since preparation")
        if manifest["script_sha256"] != hashlib.sha256(Path(__file__).read_bytes()).hexdigest():
            raise ValueError("runner changed since preparation; prepare a new run")
        if args.command == "probe":
            env = new_env(manifest, manifest["games"][0])
            request = env.teacher_request(allow_concede=False)
            for i, client in enumerate(deciders(manifest, args.timeout)):
                response = client.choose(request, root / "probes" / str(i))
                print(canonical({"model": client.model, "action_index": response["answer"]["action_index"],
                                 "seconds": response["elapsed_seconds"], "usage": response["usage"]}), flush=True)
            return
        stop = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = [pool.submit(play_game, root, manifest, job, args.timeout, stop) for job in manifest["games"]]
            for future in as_completed(futures):
                future.result()
                report(root, manifest)
        print(canonical(report(root, manifest)), flush=True)


if __name__ == "__main__":
    main()
