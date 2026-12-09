"""Delegation: choose the author and the second-pass reviewer for a task from the model table.

The table (scores per task type, from your own test tasks) decides, not the models.
The reviewer comes from a different model family where one is available, so its
mistakes are less likely to line up with the author's.
"""
from __future__ import annotations


class Router:
    def __init__(self, cfg, warm=None):
        self.cfg = cfg
        self.warm = warm  # the model that is loaded while routing happens, if any

    def _near(self, candidate, best, role: str, ttype: str) -> bool:
        margin = self.cfg.routing.reuse_margin
        return self.score(candidate, role, ttype) >= self.score(best, role, ttype) - margin

    @staticmethod
    def family(model) -> str:
        return model.family or model.id

    def score(self, model, role: str, ttype: str) -> float:
        table = dict(model.scores)
        if role == "reviewer":
            table.update(model.review_scores)
        return float(table.get(ttype, table.get("default", 0)))

    def ranked(self, role: str, ttype: str, exclude=()) -> list:
        pool = [m for m in self.cfg.enabled_models() if m.id not in exclude]
        return sorted(pool, key=lambda m: -self.score(m, role, ttype))  # stable: config order breaks ties

    def _usable(self, model_id, exclude) -> bool:
        model = self.cfg.models.get(model_id) if model_id else None
        return bool(model and model.enabled and model_id not in exclude)

    def pick_author(self, ttype: str, exclude=()):
        override = self.cfg.routing.overrides.get(ttype, {}).get("author")
        if self._usable(override, exclude):
            return override
        ranked = self.ranked("author", ttype, exclude)
        if not ranked:
            return None
        # A model that is already loaded saves a switch: use it when it is as good (within the margin).
        warm = next((m for m in ranked if m.id == self.warm), None)
        if warm and self.cfg.routing.prefer_loaded and self._near(warm, ranked[0], "author", ttype):
            return warm.id
        return ranked[0].id

    def pick_reviewer(self, ttype: str, author: str, exclude=()):
        override = self.cfg.routing.overrides.get(ttype, {}).get("reviewer")
        if self._usable(override, exclude):
            return override
        ranked = self.ranked("reviewer", ttype, exclude)
        writer = self.cfg.models[author]
        pools = [
            [m for m in ranked if self.family(m) != self.family(writer)],
            [m for m in ranked if m.id != author],
            [m for m in ranked if m.id == author] if self.cfg.routing.allow_self_review else [],
        ]
        for pool in pools:
            if not pool:
                continue
            best = pool[0]
            # The model that did the scoping (or was already loaded) is the cheapest to come
            # back to, so prefer it when it is as good (within the margin).
            preferred = self.warm or self.cfg.routing.scoper
            reuse = next((m for m in pool if m.id == preferred), None)
            if reuse and self._near(reuse, best, "reviewer", ttype):
                return reuse.id
            return best.id
        return None

    def assign(self, ttype: str, want_author=None, want_reviewer=None, exclude=()) -> tuple:
        author = want_author if self._usable(want_author, exclude) else self.pick_author(ttype, exclude)
        if author is None:
            return None, None
        if self._usable(want_reviewer, exclude) and want_reviewer != author:
            return author, want_reviewer
        return author, self.pick_reviewer(ttype, author, exclude)

    def replacement(self, role: str, task: dict, failed: str, exclude=()):
        """Next model to try for a role after `failed` could not do it."""
        exclude = set(exclude) | {failed}
        fallback = self.cfg.models[failed].fallback if failed in self.cfg.models else ""
        if self._usable(fallback, exclude) and not (role == "reviewer" and fallback == task["author"]):
            return fallback
        if role == "author":
            return self.pick_author(task["type"], exclude)
        return self.pick_reviewer(task["type"], task["author"], exclude)

    def relation(self, author: str, reviewer: str) -> str:
        if not author or not reviewer:
            return ""
        if author == reviewer:
            return "self-review"
        if self.family(self.cfg.models[author]) == self.family(self.cfg.models[reviewer]):
            return "same family"
        return ""
