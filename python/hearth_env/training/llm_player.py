"""A seat played by the language model the teacher asks.

Every decision with a choice is one expert request, the same the teacher
answers for labels and the client's LLM opponent is sent, and the first choice
of the answer is played. Answers are kept by request, so a game that is played
again with the same seed and the same opponent costs nothing up to the point
where it differs.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Sequence

from hearth_env._native import teacher_system_prompt, validate_expert_label_json

from .teacher import canonical, codex_label


class LlmPolicy:
    def __init__(
        self,
        directory: str | Path,
        *,
        model: str,
        effort: str = "medium",
        timeout: int = 180,
        attempts: int = 3,
        executable: str = "codex",
        game: int = 0,
        tag: str = "",
    ) -> None:
        self.directory = Path(directory).resolve()
        self.model, self.effort = model, effort
        self.timeout, self.attempts, self.executable = timeout, attempts, executable
        self.game, self.tag = game, tag
        # Set by whoever seats this policy: the requests are made from it.
        self.env = None
        self.identity = {
            "model": model,
            "effort": effort,
            "transport": "codex-exec-v1",
            "prompt": teacher_system_prompt(),
        }

    def _log(self, **entry: Any) -> None:
        folder = self.directory / "log"
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / f"{os.getpid()}.jsonl").open("a") as log:
            log.write(json.dumps({"tag": self.tag, "game": self.game, **entry}) + "\n")

    def choose(self, decision: dict[str, Any], self_deck: Sequence[str]) -> int:
        legal = [a["index"] for a in decision["actions"] if a["kind"] != "concede"]
        if len(legal) == 1:
            # Nothing to decide, so nothing to ask.
            self._log(forced=True, action=legal[0])
            return legal[0]
        request = self.env.teacher_request(allow_concede=False)
        key = hashlib.sha256(canonical([self.identity, request]).encode()).hexdigest()
        folder = self.directory / "calls" / key[:2] / key
        saved = folder / "label.json"
        started = time.monotonic()
        if saved.exists():
            answer, cached = json.loads(saved.read_text()), True
        else:
            cached = False
            text = canonical(request)
            for attempt in range(1, self.attempts + 1):
                # An answer an earlier run could not use may be usable now.
                answer = self._repaired(text, folder / f"attempt-{attempt}")
                if answer is not None:
                    break
                try:
                    answer = codex_label(
                        text,
                        folder / f"attempt-{attempt}",
                        self.directory / "empty-workspace",
                        model=self.model,
                        effort=self.effort,
                        timeout=self.timeout,
                        executable=self.executable,
                    )
                    break
                except Exception as error:
                    answer = self._repaired(text, folder / f"attempt-{attempt}")
                    if answer is not None:
                        break
                    # Asking again does not help against a spent allowance.
                    if attempt == self.attempts or "rate_limited" in str(error):
                        self._log(key=key, error=str(error)[:200], attempt=attempt)
                        raise
            partial = folder / f"label.{os.getpid()}.tmp"
            partial.write_text(json.dumps(answer))
            partial.replace(saved)
        action = int(answer["label"]["action_index"])
        if action not in legal:
            raise RuntimeError(f"the language model chose action {action}, which is not legal")
        self._log(
            key=key,
            cached=cached,
            action=action,
            elapsed=round(time.monotonic() - started, 2),
            usage=answer.get("usage", {}),
            **({"repaired": True} if answer.get("repaired") else {}),
        )
        return action

    def _repaired(self, request_text: str, attempt: Path) -> dict[str, Any] | None:
        """The answer in ``attempt`` if all it lacks is bookkeeping.

        The model has to copy the request's 64-character id and sometimes
        miscopies it, or leaves its own choice out of the acceptable actions.
        Each call sees one request only, so the answer is to that request; the
        choice itself is still checked to be legal for it.
        """
        try:
            answer = json.loads((attempt / "answer.json").read_text())
            answer["request_id"] = json.loads(request_text)["request_id"]
            choice = answer["action_index"]
            if choice not in answer.get("acceptable_actions", []):
                answer["acceptable_actions"] = [choice, *answer.get("acceptable_actions", [])]
            label = json.loads(validate_expert_label_json(request_text, json.dumps(answer)))
            usage = {}
            for line in (attempt / "events.jsonl").read_text().splitlines():
                event = json.loads(line)
                if event.get("type") == "turn.completed":
                    usage = event.get("usage", {})
        except Exception:
            return None
        return {"label": label, "requested_model": self.model, "usage": usage, "repaired": True}
