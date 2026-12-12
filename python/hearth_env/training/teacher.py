"""Persistent expert queue. Rust owns requests/validation; Codex owns account auth."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from hearth_env._native import teacher_system_prompt, validate_expert_label_json


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def codex_label(
    request_text,
    attempt,
    workspace,
    *,
    model,
    effort,
    timeout,
    executable="codex",
):
    """One answer to an expert request from ``codex exec``, checked against it.

    ``attempt`` receives the request, the schema, the events and the answer.
    Raises ``RuntimeError`` naming what went wrong: ``teacher_timeout``,
    ``teacher_used_tools``, ``teacher_rate_limited`` or
    ``teacher_process_failed_<code>``; an answer that does not fit the request
    raises from ``validate_expert_label_json``.
    """
    request = json.loads(request_text)
    attempt = Path(attempt)
    attempt.mkdir(parents=True, exist_ok=True)
    answer_path = attempt / "answer.json"
    # The schema is rendered at the very start of the prompt. It must be
    # identical for every request: a schema naming this request's id or
    # legal indices gives each call a unique prefix, and the provider's
    # prompt cache then never hits (0 of 273M input tokens were cached in
    # the 2026-12-07 run). The answer is checked against the request by
    # validate_expert_label_json below instead.
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "request_id": {"type": "string"},
            "action_index": {"type": "integer"},
            "acceptable_actions": {"type": "array", "items": {"type": "integer"}},
            "reason": {"type": "string"},
        },
        "required": ["request_id", "action_index", "acceptable_actions", "reason"],
    }
    (attempt / "schema.json").write_text(canonical(schema))
    (attempt / "request.json").write_text(request_text)
    work = Path(workspace)
    work.mkdir(parents=True, exist_ok=True)
    instruction = (
        teacher_system_prompt()
        + "\nDo not use tools, inspect files, or search. Decide only from supplied game data. Never choose disabled_actions."
    )
    command = [
        executable,
        "exec",
        "--ephemeral",
        "--ignore-user-config",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "--cd",
        str(work),
        "--model",
        model,
        "--color",
        "never",
        "--json",
        "--output-schema",
        str(attempt / "schema.json"),
        "--output-last-message",
        str(answer_path),
        "-c",
        f'model_reasoning_effort="{effort}"',
        "-c",
        "developer_instructions=" + json.dumps(instruction),
        "-",
    ]
    process_env = dict(os.environ)
    process_env["RUST_LOG"] = "error"
    # Use the user's saved ChatGPT login; do not switch to API billing.
    process_env.pop("CODEX_API_KEY", None)
    process_env.pop("OPENAI_API_KEY", None)
    with subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=process_env,
        start_new_session=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(request_text, timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
            raise RuntimeError("teacher_timeout")
    (attempt / "events.jsonl").write_text(stdout)
    usage, response_id, complete = {}, None, False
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
        if event.get("type") == "item.completed" and event.get("item", {}).get(
            "type"
        ) in {"command_execution", "mcp_tool_call", "web_search"}:
            raise RuntimeError("teacher_used_tools")
    if process.returncode or not complete or not answer_path.exists():
        lowered = (stdout + stderr).lower()
        if any(
            s in lowered
            for s in (
                "usage limit",
                "rate limit",
                "quota",
                "too many requests",
                "429",
            )
        ):
            raise RuntimeError("teacher_rate_limited")
        raise RuntimeError(f"teacher_process_failed_{process.returncode}")
    label = json.loads(
        validate_expert_label_json(request_text, answer_path.read_text())
    )
    return {
        "label": label,
        "requested_model": model,
        "response_id": response_id,
        "prompt_version": request["position"]["prompt_version"],
        "usage": usage,
    }


class TeacherQueue:
    def __init__(
        self,
        directory,
        *,
        model="gpt-5.6-terra",
        effort="medium",
        workers=2,
        budget=1000,
        timeout=180,
        max_pending=32,
        executable="codex",
    ):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "requests.sqlite3"
        self.model, self.effort = model, effort
        self.workers, self.budget, self.timeout = workers, budget, timeout
        self.released_budget = budget
        self.max_pending, self.executable = max_pending, executable
        if min(workers, budget, timeout, max_pending) <= 0:
            raise ValueError("teacher capacity, budget and timeout must be positive")
        self.stop = threading.Event()
        self.rate_limited = False
        self.pool = None
        self.futures = []
        self._sample_cache = {}
        self.identity = {
            "model": model,
            "effort": effort,
            "transport": "codex-exec-v1",
            "prompt": teacher_system_prompt(),
        }
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS requests (
                key TEXT PRIMARY KEY, request TEXT NOT NULL, sample TEXT NOT NULL,
                priority REAL NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                created REAL NOT NULL, updated REAL NOT NULL, ready_at REAL NOT NULL DEFAULT 0,
                answer TEXT, usage TEXT, error TEXT, elapsed REAL NOT NULL DEFAULT 0)""")
            # Only the owning training process may start a queue (runner holds flock).
            db.execute("UPDATE requests SET status='pending' WHERE status='running'")
            attempts = db.execute(
                "SELECT COALESCE(SUM(attempts),0) FROM requests"
            ).fetchone()[0]
            if attempts < budget:
                db.execute(
                    "UPDATE requests SET status='pending' WHERE status='budget_exhausted'"
                )

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def key(self, request):
        return hashlib.sha256(canonical([self.identity, request]).encode()).hexdigest()

    def submit(self, request, sample, *, priority=0):
        key, now = self.key(request), time.time()
        with self.connection() as db:
            existing = db.execute(
                "SELECT status FROM requests WHERE key=?", (key,)
            ).fetchone()
            if existing and existing["status"] != "expired":
                return key, "cached"
            pending = db.execute(
                "SELECT COUNT(*) FROM requests WHERE status IN ('pending','running')"
            ).fetchone()[0]
            attempts = db.execute(
                "SELECT COALESCE(SUM(attempts),0) FROM requests"
            ).fetchone()[0]
            if pending >= self.max_pending or attempts + pending >= self.budget:
                return None, "budget_or_capacity"
            if existing:
                db.execute(
                    "UPDATE requests SET sample=?,priority=?,status='pending',created=?,updated=? WHERE key=?",
                    (canonical(sample), priority, now, now, key),
                )
                return key, "submitted"
            db.execute(
                "INSERT INTO requests(key,request,sample,priority,status,created,updated) VALUES(?,?,?,?,'pending',?,?)",
                (key, canonical(request), canonical(sample), priority, now, now),
            )
        return key, "submitted"

    def release(self, limit):
        """Pace calls without treating unreleased credits as hard exhaustion."""
        self.released_budget = max(0, min(int(limit), self.budget))

    def retire_before(self, actor_iteration):
        # Only requests that have never reached the teacher may expire. A retry
        # keeps its existing retry policy and accounting.
        with self.connection() as db:
            cursor = db.execute(
                """UPDATE requests SET status='expired',updated=?
                WHERE status='pending' AND attempts=0
                  AND COALESCE(json_extract(sample,'$.actor_iteration'),0)<?""",
                (time.time(), actor_iteration),
            )
            return cursor.rowcount

    def result(self, key):
        with self.connection() as db:
            row = db.execute(
                "SELECT status,answer FROM requests WHERE key=?", (key,)
            ).fetchone()
        return (
            (row["status"], json.loads(row["answer"]) if row["answer"] else None)
            if row
            else ("missing", None)
        )

    def _claim(self):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            attempts = db.execute(
                "SELECT COALESCE(SUM(attempts),0) FROM requests"
            ).fetchone()[0]
            if attempts >= self.budget:
                db.execute(
                    "UPDATE requests SET status='budget_exhausted' WHERE status='pending'"
                )
                return None
            if attempts >= self.released_budget:
                return None
            row = db.execute(
                "SELECT * FROM requests WHERE status='pending' AND ready_at<=? ORDER BY priority DESC,created LIMIT 1",
                (time.time(),),
            ).fetchone()
            if row:
                db.execute(
                    "UPDATE requests SET status='running',attempts=attempts+1,updated=? WHERE key=?",
                    (time.time(), row["key"]),
                )
                return dict(row)
        return None

    def _call(self, row):
        attempt = self.directory / row["key"] / f"attempt-{row['attempts'] + 1}"
        return codex_label(
            row["request"],
            attempt,
            self.directory / "empty-workspace",
            model=self.model,
            effort=self.effort,
            timeout=self.timeout,
            executable=self.executable,
        )

    def _worker(self):
        while not self.stop.is_set():
            row = self._claim()
            if row is None:
                self.stop.wait(0.25)
                continue
            started = time.monotonic()
            try:
                answer = self._call(row)
                with self.connection() as db:
                    db.execute(
                        "UPDATE requests SET status='validated',answer=?,usage=?,elapsed=?,updated=? WHERE key=?",
                        (
                            canonical(answer),
                            canonical(answer["usage"]),
                            time.monotonic() - started,
                            time.time(),
                            row["key"],
                        ),
                    )
            except Exception as error:  # noqa: BLE001 -- isolate failed requests and preserve retry state
                category = (
                    str(error)
                    if isinstance(error, RuntimeError)
                    else type(error).__name__
                )
                limited = category == "teacher_rate_limited"
                exhausted = row["attempts"] >= 2
                with self.connection() as db:
                    db.execute(
                        "UPDATE requests SET status=?,error=?,elapsed=?,updated=?,ready_at=? WHERE key=?",
                        (
                            "failed" if exhausted or limited else "pending",
                            category,
                            time.monotonic() - started,
                            time.time(),
                            time.time() + 10 * (row["attempts"] + 1),
                            row["key"],
                        ),
                    )
                    if limited:
                        # Preserve pending requests for a later explicitly resumed run.
                        self.rate_limited = True
                        self.stop.set()

    def start(self):
        self.pool = ThreadPoolExecutor(
            max_workers=self.workers, thread_name_prefix="terra-teacher"
        )
        self.futures = [self.pool.submit(self._worker) for _ in range(self.workers)]

    def samples(self, split="train"):
        from .trajectory import TrainingSample

        output = []
        with self.connection() as db:
            keys = [
                r[0]
                for r in db.execute(
                    "SELECT key FROM requests WHERE status='validated' ORDER BY created"
                )
            ]
            rows = [
                db.execute(
                    "SELECT key,sample,answer FROM requests WHERE key=?", (key,)
                ).fetchone()
                for key in keys
                if key not in self._sample_cache
            ]
        for row in rows:
            sample, answer = json.loads(row["sample"]), json.loads(row["answer"])
            label = answer["label"]
            self._sample_cache[row["key"]] = (
                sample["split"],
                TrainingSample(
                    sample["decision"],
                    sample["self_deck"],
                    label["action_index"],
                    0.0,
                    acceptable_actions=tuple(label["acceptable_actions"]),
                ),
            )
        for key in keys:
            stored_split, sample = self._sample_cache[key]
            if stored_split == split:
                output.append((key, sample))
        return output

    def summary(self):
        result = {
            "model": self.model,
            "call_budget": self.budget,
            "released_budget": self.released_budget,
        }
        with self.connection() as db:
            result["states"] = dict(
                db.execute(
                    "SELECT status,COUNT(*) FROM requests GROUP BY status"
                ).fetchall()
            )
            result["calls"] = db.execute(
                "SELECT COALESCE(SUM(attempts),0) FROM requests"
            ).fetchone()[0]
            rows = db.execute(
                "SELECT usage FROM requests WHERE usage IS NOT NULL"
            ).fetchall()
        result["usage"] = {}
        for row in rows:
            for k, v in json.loads(row["usage"]).items():
                if isinstance(v, (int, float)):
                    result["usage"][k] = result["usage"].get(k, 0) + v
        result["rate_limited"] = self.rate_limited
        return result

    def close(self):
        self.stop.set()
        if self.pool is not None:
            self.pool.shutdown(wait=True)
        for future in self.futures:
            future.result()
