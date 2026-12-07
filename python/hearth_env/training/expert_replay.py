"""Expert reuse accounting, shared by joint PPO/BC and standalone BC updates."""

from __future__ import annotations

import random


class ExpertReplay:
    def __init__(self, *, max_uses=32, seed=0, state=None):
        if max_uses < 1:
            raise ValueError("expert max_uses must be positive")
        self.max_uses = max_uses
        self.samples = {}
        self.uses = dict((state or {}).get("uses", {}))
        self.rng = random.Random(seed)
        if state:
            self.rng.setstate(state["rng"])

    def add(self, labels):
        for key, sample in labels:
            self.samples[key] = sample
            self.uses.setdefault(key, 0)

    @property
    def current_limit(self):
        # Few distinct decisions cannot support hundreds of repetitions each.
        # This grows with evidence diversity, never with elapsed training time.
        return min(self.max_uses, 4 + len(self.samples) // 16)

    def take(self, count, *, require_full=False):
        candidates = [k for k in self.samples if self.uses[k] < self.current_limit]
        if require_full and len(candidates) < count:
            return []
        self.rng.shuffle(candidates)
        candidates.sort(key=lambda k: self.uses[k])
        chosen = candidates[:count]
        for key in chosen:
            self.uses[key] += 1
        return [self.samples[key] for key in chosen]

    def state(self):
        return {"uses": dict(self.uses), "rng": self.rng.getstate()}

    def summary(self):
        counts = list(self.uses.values())
        return {
            "labels": len(self.samples),
            "presentations": sum(counts),
            "current_limit": self.current_limit,
            "max_uses": max(counts, default=0),
            "remaining": sum(max(self.current_limit - n, 0) for n in counts),
        }
