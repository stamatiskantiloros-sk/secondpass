"""The job pipeline: scope, route, draft, review, revise, check.

Work is scheduled by model, not by task: everything the loaded model can do is done
before the next switch. Every finished step is committed to the store first, so a failed
switch, a crashed engine or a killed orchestrator costs one retry and never the job.
"""
from __future__ import annotations

import difflib
import json
import re
import shutil
import tempfile
from pathlib import Path

from . import client, parse, prompts, tune
from .checks import run_checks
from .config import SEVERITIES
from .router import Router
from .supervisor import Supervisor, SwapError, origin

ACTIVE = ("draft", "review")
SETTLED = ("done", "flagged")
SEVERITY_ALIASES = {
    "critical": "blocker",
    "high": "major",
    "medium": "major",
    "moderate": "major",
    "low": "minor",
    "nit": "minor",
    "info": "minor",
    "suggestion": "minor",
}
_STRINGS = {"type": "array", "items": {"type": "string"}}
PLAN_SCHEMA = {
    "type": "object",
    "required": ["tasks"],
    "properties": {
        "tasks": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "required": ["id", "title", "spec"],
                "properties": {
                    "id": {"type": "string", "minLength": 1},
                    "title": {"type": "string", "minLength": 1},
                    "spec": {"type": "string", "minLength": 1},
                    "type": {"type": "string"},
                    "acceptance": _STRINGS,
                    "depends_on": _STRINGS,
                    "inputs": _STRINGS,
                    "outputs": _STRINGS,
                },
            },
        }
    },
}
REVIEW_SCHEMA = {
    "type": "object",
    "required": ["findings"],
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["severity", "issue"],
                "properties": {
                    "severity": {"type": "string", "enum": list(SEVERITIES)},
                    "issue": {"type": "string", "minLength": 1},
                },
            },
        }
    },
}


class StepFailed(Exception):
    """A loaded model could not produce a usable result for a step."""


class JobBlocked(Exception):
    """The job cannot move at all right now (for example: no model can be loaded)."""


def check_plan(plan, cfg) -> list:
    errors = parse.validate(plan, PLAN_SCHEMA)
    if errors:
        return errors
    tasks = plan["tasks"]
    ids = [t["id"] for t in tasks]
    if len(set(ids)) != len(ids):
        errors.append("task ids must be unique")
    if len(ids) > cfg.run.max_tasks:
        errors.append(f"at most {cfg.run.max_tasks} tasks are allowed, got {len(ids)}")
    for task in tasks:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", task["id"]):
            errors.append(f"task id {task['id']!r} may only use letters, digits, '_' and '-'")
        for dep in task.get("depends_on") or []:
            if dep not in ids or dep == task["id"]:
                errors.append(f"task {task['id']} depends on unknown task {dep!r}")
        for key in ("inputs", "outputs"):
            for path in task.get(key) or []:
                try:
                    parse.safe_relpath(path)
                except ValueError as exc:
                    errors.append(f"task {task['id']} {key}: {exc}")
    if not errors:
        pending = {t["id"]: set(t.get("depends_on") or []) for t in tasks}
        settled = set()
        while pending:
            ready = [tid for tid, deps in pending.items() if deps <= settled]
            if not ready:
                errors.append("task dependencies form a cycle")
                break
            for tid in ready:
                settled.add(tid)
                del pending[tid]
    return errors


def reset_for_retry(cfg, store, job_id: str, flagged: bool = False) -> int:
    """Put blocked (and optionally flagged) tasks back into the queue. Finished work is kept."""
    router = Router(cfg)
    count = 0
    for t in store.tasks(job_id):
        fresh = {"author": [], "reviewer": []}
        if t["stage"] == "blocked":
            store.update_task(job_id, t["id"], stage=t.get("blocked_from") or "draft", tried=fresh)
            count += 1
        elif t["stage"] == "flagged" and flagged:
            if t.get("flag_kind") == "unreviewed":
                reviewer = t["reviewer"] or router.pick_reviewer(t["type"], t["author"])
                store.update_task(job_id, t["id"], stage="review", reviewer=reviewer, tried=fresh)
            else:
                store.update_task(
                    job_id, t["id"], stage="draft", round=1, tried=fresh, reviewed_round=None, revised_round=None
                )
            count += 1
    return count


def _bullets(items) -> str:
    return "\n".join(f"- {item}" for item in items) if items else "- (none given)"


def _rank(severity: str) -> int:
    return SEVERITIES.index(severity) if severity in SEVERITIES else 1


def _findings_text(findings: list) -> str:
    lines = []
    for f in findings:
        line = f"- [{f['severity']}] {f.get('location') or 'general'}: {f['issue']}"
        if f.get("suggestion"):
            line += f" Suggested fix: {f['suggestion']}"
        lines.append(line)
    return "\n".join(lines) or "- (none)"


class Pipeline:
    def __init__(self, cfg, store, job_id: str, log=print):
        self.cfg = cfg
        self.store = store
        self.job_id = job_id
        self.log = log
        self.job = store.job(job_id)
        self.dir = cfg.state_dir / "jobs" / job_id
        self.ws = self.dir / "workspace"
        self.ws.mkdir(parents=True, exist_ok=True)
        self.router = Router(cfg)
        self.sup = Supervisor(cfg, store, job_id, log)

    # entry point ----------------------------------------------------------
    def run(self) -> str:
        self.store.set_job(self.job_id, status="running")
        try:
            if self.cfg.discovery.enabled:
                # Look before touching anything: what is loaded, by whom, how full the hardware is.
                key = "hardware_at_resume" if "hardware_at_start" in self.job["meta"] else "hardware_at_start"
                self.store.set_job(self.job_id, **{key: self.sup.discover()})
            if not self.store.tasks(self.job_id):
                self._scope()
            if self.store.job(self.job_id)["meta"].get("plan_only"):
                status = "planned"
            else:
                self._gate()
                self._loop()
                status = self._finish()
        except JobBlocked as exc:
            self.log(f"blocked: {exc}")
            self.store.set_job(self.job_id, note=str(exc))
            status = "blocked"
        except KeyboardInterrupt:
            self.store.set_job(self.job_id, status="interrupted")
            self.log("interrupted; the loaded model is left running. Run 'resume' to continue.")
            raise
        self.store.set_job(self.job_id, status=status)
        self._report(status)
        if self.cfg.run.unload_when_done and status != "planned":
            self.sup.unload()
        return status

    # scoping --------------------------------------------------------------
    def _scope(self) -> None:
        supplied = self.job["meta"].get("plan")
        if supplied:
            errors = check_plan(supplied, self.cfg)
            if errors:
                raise JobBlocked("the plan file is invalid: " + "; ".join(errors[:8]))
            plan = supplied
        else:
            plan = self._scope_with_model()
        honour = bool(supplied) or self.cfg.routing.mode == "scoper"
        rt = self.cfg.routing
        self.router.warm = self.sup.current_id  # whatever is loaded now is the cheapest model to use next
        tasks = []
        for raw in plan["tasks"]:
            ttype = raw.get("type") if raw.get("type") in rt.task_types else rt.default_type
            author, reviewer = self.router.assign(
                ttype,
                raw.get("author") if honour else None,
                raw.get("reviewer") if honour else None,
            )
            tasks.append(
                {
                    "id": raw["id"],
                    "title": raw["title"],
                    "type": ttype,
                    "spec": raw["spec"],
                    "acceptance": list(raw.get("acceptance") or []),
                    "depends_on": list(raw.get("depends_on") or []),
                    "inputs": [parse.safe_relpath(p) for p in raw.get("inputs") or []],
                    "outputs": [parse.safe_relpath(p) for p in raw.get("outputs") or []],
                    "author": author,
                    "reviewer": reviewer,
                    "stage": "draft",
                    "round": 1,
                    "files": {},
                    "draft_files": {},
                    "findings": [],
                    "tried": {"author": [], "reviewer": []},
                    "notes": [],
                }
            )
        self.store.add_tasks(self.job_id, tasks)
        (self.dir / "plan.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")
        self.store.set_job(self.job_id, summary=str(plan.get("summary", "")))
        self.log(f"plan: {len(tasks)} task(s)")
        for t in tasks:
            relation = self.router.relation(t["author"], t["reviewer"])
            extra = f" ({relation})" if relation else ""
            self.log(f"  {t['id']} [{t['type']}] {t['title']}: author {t['author']}, second pass {t['reviewer']}{extra}")

    def _parse_plan(self, text: str) -> dict:
        plan = parse.extract_json(text, dict)
        errors = check_plan(plan, self.cfg)
        if errors:
            raise ValueError("; ".join(errors[:8]))
        return plan

    def _scope_with_model(self) -> dict:
        rt = self.cfg.routing
        order = [rt.scoper]
        loaded = self.sup.current_id
        if rt.prefer_loaded and loaded and loaded != rt.scoper and self.cfg.models[loaded].enabled:
            # A model is already loaded. Let it do the scoping if it is as good at it as the
            # configured scoper (the "scope" score, within reuse_margin); that saves a switch.
            gap = self.router.score(self.cfg.models[rt.scoper], "author", "scope") - self.router.score(
                self.cfg.models[loaded], "author", "scope"
            )
            if gap <= rt.reuse_margin:
                self.log(f"scoping with {loaded} because it is already loaded (configured scoper: {rt.scoper})")
                order.insert(0, loaded)
            else:
                self.log(f"{loaded} is loaded, but {rt.scoper} scores {gap:g} higher for scoping; switching")
        fallback = self.cfg.models[rt.scoper].fallback
        if fallback and fallback not in order:
            order.append(fallback)
        order += [m.id for m in self.cfg.enabled_models() if m.id not in order]
        text = prompts.render(
            self.cfg,
            "scope",
            problem=self.job["problem"],
            file_tree=self._tree(),
            task_types=", ".join(rt.task_types),
            max_tasks=self.cfg.run.max_tasks,
            model_section=self._model_cards(),
        )
        pseudo = {"id": "_plan", "round": 0}
        last = None
        for model_id in order:
            if not self.cfg.models[model_id].enabled:
                continue
            try:
                model = self.sup.ensure(model_id)
                return self._call(model, "scope", pseudo, text, self._parse_plan, self.cfg.sampling.scope)
            except (SwapError, StepFailed) as exc:
                last = exc
                self.log(f"scoping with {model_id} failed: {exc}")
        raise JobBlocked(f"no model could produce a plan ({last})")

    def _tree(self) -> str:
        paths = sorted(str(p.relative_to(self.ws)) for p in self.ws.rglob("*") if p.is_file())
        if not paths:
            return "(empty)"
        shown = paths[:200]
        more = f"\n... and {len(paths) - 200} more" if len(paths) > 200 else ""
        return "\n".join(f"- {p}" for p in shown) + more

    def _model_cards(self) -> str:
        if self.cfg.routing.mode != "scoper":
            return ""
        lines = ["", "## Available models"]
        for m in self.cfg.enabled_models():
            lines.append(f"- {m.id} (family {self.router.family(m)}): scores {m.scores}. {m.notes}".rstrip())
        lines.append(
            'You may add "author" and "reviewer" (model ids from this list) to a task. '
            "The reviewer must be a different model from the author, from a different family where possible."
        )
        return "\n".join(lines) + "\n"

    # the evidence gate ----------------------------------------------------
    def _gate(self) -> None:
        """No task work starts until every model in the plan has evidence that it works with
        its current config. Missing evidence is gathered now, or the job stops here."""
        mode = self.cfg.verification.mode
        if mode == "off":
            return
        tasks = [t for t in self.store.tasks(self.job_id) if t["stage"] in ACTIVE]
        needed = []
        for role in ("author", "reviewer"):
            for t in tasks:
                if t[role] and t[role] not in needed:
                    needed.append(t[role])
        missing = {m: why for m in needed if (why := self.sup.lacks(self.cfg.models[m]))}
        self.store.set_job(self.job_id, gate={"needed": needed, "lacked_evidence": missing, "mode": mode})
        if not missing:
            if needed:
                self.log(f"evidence gate: every model in the plan has valid evidence ({', '.join(needed)})")
            return
        listing = "; ".join(f"{m} ({why})" for m, why in missing.items())
        if mode == "strict":
            raise JobBlocked(
                f"evidence gate: no valid evidence for {listing}. Run 'secondpass verify', then resume this job"
            )
        if mode == "on_load":
            self.log(f"evidence gate: {listing}; each will be verified when it is first loaded")
            return
        self.log(f"evidence gate: verifying before any task work: {listing}")
        drafts = [t["author"] for t in tasks if t["stage"] == "draft"]
        busiest = max(set(drafts), key=drafts.count) if drafts else None
        current = self.sup.current_id
        # Loaded model first (no switch needed); the model with the most drafting to do last, so
        # it is the one left loaded when the work starts.
        for model_id in sorted(missing, key=lambda m: (m != current, m == busiest)):
            try:
                self.sup.ensure(model_id)
            except SwapError as exc:
                self.log(f"evidence gate: {exc}; its tasks will be routed to another model")

    # scheduling -----------------------------------------------------------
    def _loop(self) -> None:
        while True:
            tasks = self.store.tasks(self.job_id)
            stage = {t["id"]: t["stage"] for t in tasks}
            work, changed = {}, False
            for t in tasks:
                if t["stage"] not in ACTIVE:
                    continue
                deps = [stage[d] for d in t["depends_on"]]
                if "blocked" in deps:
                    self._block(t, "a task it depends on is blocked")
                    changed = True
                    continue
                if t["stage"] == "draft":
                    if not all(s in SETTLED for s in deps):
                        continue
                    need = t["author"]
                else:
                    need = t["reviewer"]
                if need is None or need in self.sup.unavailable:
                    self._reassign(t, need, self.sup.unavailable.get(need, "no model assigned"))
                    changed = True
                    continue
                work.setdefault(need, []).append(t)
            if changed:
                continue
            if not work:
                return
            model_id = self._pick(work)
            try:
                model = self.sup.ensure(model_id)
            except SwapError:
                continue  # now marked unavailable; the next pass routes around it
            for t in work[model_id]:
                t = self.store.task(self.job_id, t["id"])
                try:
                    if t["stage"] == "draft":
                        self._draft(t, model)
                    else:
                        self._review(t, model)
                except StepFailed as exc:
                    self.log(f"  [{t['id']}] {t['stage']} failed on {model_id}: {exc}")
                    self._reassign(self.store.task(self.job_id, t["id"]), model_id, str(exc))
                except SwapError as exc:
                    self.log(f"lost {model_id}: {exc}")
                    break

    def _pick(self, work: dict) -> str:
        """Stay on the loaded model while it has work; otherwise load the one with most to do.
        Drafting goes first because it creates review work to batch."""
        current = self.sup.current_id
        if current in work:
            return current
        return max(work, key=lambda m: (any(t["stage"] == "draft" for t in work[m]), len(work[m])))

    def _note(self, t: dict, message: str) -> list:
        return list(t.get("notes") or []) + [message]

    def _block(self, t: dict, reason: str) -> None:
        self.log(f"  [{t['id']}] blocked: {reason}")
        self.store.update_task(
            self.job_id, t["id"], stage="blocked", blocked_from=t["stage"], notes=self._note(t, f"blocked: {reason}")
        )

    def _reassign(self, t: dict, failed, reason: str) -> None:
        """A model could not do this task's current step: try the next candidate, else park the task."""
        role = "author" if t["stage"] == "draft" else "reviewer"
        tried = t["tried"]
        if failed and failed not in tried[role]:
            tried[role].append(failed)
        exclude = set(self.sup.unavailable) | set(tried[role])
        nxt = self.router.replacement(role, t, failed, exclude) if failed else None
        if nxt:
            fields = {role: nxt, "tried": tried}
            if role == "author":
                fields["reviewer"] = self.router.pick_reviewer(t["type"], nxt, set(self.sup.unavailable))
            fields["notes"] = self._note(t, f"{role} changed from {failed} to {nxt}: {reason}")
            self.log(f"  [{t['id']}] {role} changed from {failed} to {nxt}")
            self.store.update_task(self.job_id, t["id"], **fields)
            return
        self.store.update_task(self.job_id, t["id"], tried=tried)
        load_problem = failed in self.sup.unavailable
        if role == "reviewer" and t["files"] and not load_problem:
            self._finalize(
                t,
                t["files"],
                "flagged",
                flag_kind="unreviewed",
                note=f"the second pass could not be completed ({reason}); the unreviewed draft was kept",
            )
        else:
            self._block(t, f"no usable {role} model ({reason})")

    # steps ----------------------------------------------------------------
    def _call(self, model, phase: str, t: dict, text: str, parse_fn, temperature: float):
        """One model call with validation. Bad output gets a repair request; a dead engine gets reloaded."""
        messages = [{"role": "user", "content": text}]
        sent = messages
        invalid = transport = 0
        shrink = 1.0
        while True:
            step = self.store.step_begin(self.job_id, t["id"], phase, t["round"], model.id)
            try:
                reply = client.chat(model, sent, temperature, max_tokens=int(client.output_room(model, sent) * shrink))
            except client.CallError as exc:
                self.store.step_end(step, "failed", error=str(exc))
                self.log(f"  [{t['id']}] {phase} on {model.id}: call failed: {exc}")
                if exc.status in (400, 413, 422) and shrink > 0.3:
                    # Most likely prompt + answer did not fit the context: our token estimate
                    # was too low for this text. Ask for a shorter answer and try again.
                    shrink *= 0.6
                    continue
                if not exc.retryable:
                    raise StepFailed(str(exc)) from exc
                transport += 1
                if transport > 1 + self.cfg.run.swap_retries:
                    self.sup.mark_unavailable(model.id, f"repeated call failures: {exc}")
                    raise SwapError(f"{model.id} kept failing: {exc}") from exc
                self.sup.recover(model.id)
                continue
            answer = parse.strip_reasoning(reply.text)
            try:
                if reply.finish_reason == "length":
                    raise ValueError("the output was cut off at the token limit")
                if not answer:
                    raise ValueError("the output was empty")
                value = parse_fn(answer)
            except ValueError as exc:
                self.store.step_end(step, "invalid", output=reply.text, error=str(exc))
                invalid += 1
                self.log(f"  [{t['id']}] {phase} on {model.id}: output rejected: {exc}")
                if invalid > self.cfg.run.output_retries:
                    raise StepFailed(f"{phase} output still invalid after {invalid} attempts: {exc}") from exc
                sent = messages + [
                    {"role": "assistant", "content": answer[-4000:] or "(empty)"},
                    {
                        "role": "user",
                        "content": f"That output was rejected: {exc}\n"
                        "Send the complete answer again, in exactly the required format.",
                    },
                ]
                continue
            self.store.step_end(step, "done", output=reply.text)
            self.log(f"  [{t['id']}] {phase} on {model.id}: ok ({reply.seconds:.0f}s)")
            return value

    def _budget(self, model) -> int:
        """Rough character budget for material pasted into a prompt (about 3 characters per token)."""
        room = model.context - tune.output_reserve(model, self.cfg)
        return max(4000, int(room * (model.chars_per_token or 3.0)) - 8000)

    @staticmethod
    def _fit(files: dict, budget: int) -> tuple:
        kept = {}
        for path, content in files.items():
            if budget <= 0:
                kept[path] = "[left out: the context budget is used up]\n"
                continue
            if len(content) > budget:
                content = content[:budget] + "\n[cut short to fit the context budget]\n"
            budget -= len(content)
            kept[path] = content
        return kept, budget

    def _context(self, t: dict, budget: int) -> str:
        sections = []
        inputs = {}
        for path in t["inputs"]:
            source = self.ws / path
            if source.is_file():
                inputs[path] = source.read_text(encoding="utf-8", errors="replace")
        if inputs:
            sections.append(("Input files", inputs))
        for dep_id in t["depends_on"]:
            dep = self.store.task(self.job_id, dep_id)
            if dep["files"]:
                sections.append((f"Result of task {dep_id}: {dep['title']}", dep["files"]))
        out = []
        for title, files in sections:
            kept, budget = self._fit(files, budget)
            out.append(f"## {title}\n{parse.files_block(kept)}\n")
        return "\n".join(out)

    def _common(self, t: dict) -> dict:
        return {
            "task_id": t["id"],
            "round": t["round"],
            "title": t["title"],
            "spec": t["spec"],
            "acceptance": _bullets(t["acceptance"]),
            "outputs": _bullets(t["outputs"]) if t["outputs"] else "- (your choice of file names)",
            "problem": self.job["problem"],
        }

    def _draft(self, t: dict, model) -> None:
        budget = self._budget(model)
        feedback = ""
        if t["round"] > 1:
            current, budget = self._fit(t["files"], budget // 2)
            feedback = (
                "## This is a second attempt\n"
                "The previous version did not pass. Fix the problems below and return every file you change in full.\n\n"
                f"### Current files\n{parse.files_block(current)}\n\n"
                f"### What was wrong\n{t.get('feedback') or '(no details recorded)'}\n"
            )
        text = prompts.render(
            self.cfg, "draft", context=self._context(t, budget), feedback=feedback, **self._common(t)
        )
        files, notes = self._call(model, "draft", t, text, parse.parse_files, self.cfg.sampling.draft)
        merged = dict(t["files"]) if t["round"] > 1 else {}
        merged.update(files)
        self._mirror(t, f"round{t['round']}-draft", merged)
        self.store.update_task(
            self.job_id, t["id"], files=merged, draft_files=merged, author_notes=notes, stage="review"
        )

    def _parse_review(self, text: str) -> dict:
        review = parse.extract_json(text, dict)
        for finding in review.get("findings") or []:
            if isinstance(finding, dict) and isinstance(finding.get("severity"), str):
                sev = finding["severity"].strip().lower()
                finding["severity"] = SEVERITY_ALIASES.get(sev, sev)
        errors = parse.validate(review, REVIEW_SCHEMA)
        if errors:
            raise ValueError("; ".join(errors[:8]))
        for i, finding in enumerate(review["findings"], 1):
            finding["id"] = f"f{i}"
            finding["location"] = str(finding.get("location") or "")
            finding["suggestion"] = str(finding.get("suggestion") or "")
        return review

    def _review(self, t: dict, model) -> None:
        rnd = t["round"]
        files = dict(t["files"])
        shown, budget = self._fit(files, self._budget(model) * 2 // 3)
        common = self._common(t)
        context = self._context(t, budget)

        if t.get("reviewed_round") != rnd:
            text = prompts.render(self.cfg, "review", files=parse.files_block(shown), context=context, **common)
            review = self._call(model, "review", t, text, self._parse_review, self.cfg.sampling.review)
            (self.dir / "tasks" / t["id"]).mkdir(parents=True, exist_ok=True)
            (self.dir / "tasks" / t["id"] / f"round{rnd}-review.json").write_text(
                json.dumps(review, indent=2), encoding="utf-8"
            )
            t = self.store.update_task(
                self.job_id,
                t["id"],
                findings=review["findings"],
                review_summary=str(review.get("summary", "")),
                reviewed_round=rnd,
            )

        threshold = _rank(self.cfg.run.revise_threshold)
        actionable = [f for f in t["findings"] if _rank(f["severity"]) >= threshold]
        if actionable and t.get("revised_round") != rnd:
            text = prompts.render(
                self.cfg,
                "revise",
                files=parse.files_block(shown),
                context=context,
                findings=_findings_text(actionable),
                **common,
            )
            changed, notes = self._call(model, "revise", t, text, parse.parse_files, self.cfg.sampling.revise)
            files.update(changed)
            t = self.store.update_task(self.job_id, t["id"], files=files, revised_round=rnd, changes=notes)

        ok, report = self._task_checks(t, files)
        attempts = 0
        while not ok and attempts < self.cfg.run.fix_attempts:
            attempts += 1
            shown, _ = self._fit(files, self._budget(model) * 2 // 3)
            text = prompts.render(
                self.cfg, "fix", files=parse.files_block(shown), check_report=report, **common
            )
            changed, _ = self._call(model, "fix", t, text, parse.parse_files, self.cfg.sampling.revise)
            files.update(changed)
            t = self.store.update_task(self.job_id, t["id"], files=files)
            ok, report = self._task_checks(t, files)

        if ok:
            self._finalize(t, files, "done", check_report=report)
        elif rnd < self.cfg.run.max_rounds:
            self.log(f"  [{t['id']}] checks still failing; sending it back to the author for round {rnd + 1}")
            feedback = f"Reviewer findings:\n{_findings_text(t['findings'])}\n\nFailing check output:\n{report}"
            self.store.update_task(
                self.job_id, t["id"], files=files, stage="draft", round=rnd + 1, feedback=feedback, check_report=report
            )
        else:
            self._finalize(
                t,
                files,
                "flagged",
                check_report=report,
                flag_kind="checks",
                note=f"checks were still failing after {rnd} round(s)",
            )

    def _task_checks(self, t: dict, files: dict) -> tuple:
        cmds = list(self.cfg.checks.get("all", [])) + list(self.cfg.checks.get(t["type"], []))
        if not cmds:
            return True, ""
        with tempfile.TemporaryDirectory(prefix="secondpass-") as tmp:
            trial = Path(tmp) / "workspace"
            shutil.copytree(self.ws, trial)
            self._write(trial, files)
            return run_checks(cmds, trial, list(files), self.cfg.run.check_timeout_s)

    @staticmethod
    def _write(root: Path, files: dict) -> None:
        for path, content in files.items():
            dest = root / parse.safe_relpath(path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")

    def _mirror(self, t: dict, label: str, files: dict) -> None:
        self._write(self.dir / "tasks" / t["id"] / label, files)

    def _finalize(self, t: dict, files: dict, stage: str, check_report: str = "", flag_kind: str = "", note: str = "") -> None:
        self._write(self.ws, files)
        before = t.get("draft_files") or {}
        diff = []
        for path in sorted(set(before) | set(files)):
            diff += difflib.unified_diff(
                before.get(path, "").splitlines(keepends=True),
                files.get(path, "").splitlines(keepends=True),
                f"first-pass/{path}",
                f"second-pass/{path}",
            )
        task_dir = self.dir / "tasks" / t["id"]
        task_dir.mkdir(parents=True, exist_ok=True)
        (task_dir / "second-pass.diff").write_text("".join(diff), encoding="utf-8")
        self._mirror(t, "final", files)
        fields = {"files": files, "stage": stage, "check_report": check_report, "diff_lines": len(diff)}
        if flag_kind:
            fields["flag_kind"] = flag_kind
        if note:
            fields["notes"] = self._note(t, note)
        self.store.update_task(self.job_id, t["id"], **fields)
        self.log(f"  [{t['id']}] {stage}" + (f": {note}" if note else ""))

    # finishing ------------------------------------------------------------
    def _finish(self) -> str:
        tasks = self.store.tasks(self.job_id)
        cmds = list(self.cfg.checks.get("final", [])) + list(self.job["meta"].get("checks", []))
        final = {"ran": False, "ok": True, "report": ""}
        if cmds and any(t["stage"] in SETTLED for t in tasks):
            self.log("running final checks")
            ok, report = run_checks(cmds, self.ws, [], self.cfg.run.check_timeout_s)
            attempts = 0
            while not ok and attempts < self.cfg.run.fix_attempts:
                attempts += 1
                if not self._final_fix(report):
                    break
                ok, report = run_checks(cmds, self.ws, [], self.cfg.run.check_timeout_s)
            final = {"ran": True, "ok": ok, "report": report}
            self.log("final checks " + ("passed" if ok else "FAILED"))
        self.store.set_job(self.job_id, final_checks=final)
        stages = [t["stage"] for t in tasks]
        if "blocked" in stages:
            return "blocked"
        if "flagged" in stages or not final["ok"]:
            return "flagged"
        return "done"

    def _final_fix(self, report: str) -> bool:
        """Give whichever model is loaded one go at making the final checks pass."""
        model_id = self.sup.current_id or self.cfg.routing.scoper
        files = {}
        for path in sorted(self.ws.rglob("*")):
            if path.is_file() and path.stat().st_size < 200_000:
                try:
                    files[str(path.relative_to(self.ws))] = path.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    continue
        pseudo = {"id": "_final", "round": 0}
        try:
            model = self.sup.ensure(model_id)
            shown, _ = self._fit(files, self._budget(model))
            text = prompts.render(
                self.cfg,
                "fix",
                task_id="_final",
                round=0,
                title="the whole job",
                spec=self.job["problem"],
                acceptance="- every final check passes",
                files=parse.files_block(shown),
                check_report=report,
            )
            changed, _ = self._call(model, "fix", pseudo, text, parse.parse_files, self.cfg.sampling.revise)
        except (SwapError, StepFailed) as exc:
            self.log(f"final fix was not possible: {exc}")
            return False
        self._write(self.ws, changed)
        self._write(self.dir / "tasks" / "_final" / "fix", changed)
        return True

    def _report(self, status: str) -> None:
        job = self.store.job(self.job_id)
        tasks = self.store.tasks(self.job_id)
        events = self.store.events(self.job_id)
        meta = job["meta"]
        lines = [f"# secondpass report: job {self.job_id}", "", f"**Status:** {status}", ""]
        if meta.get("note"):
            lines += [f"**Note:** {meta['note']}", ""]
        lines += ["## Problem", "", job["problem"].strip(), ""]
        if meta.get("summary"):
            lines += [f"**Plan:** {meta['summary']}", ""]
        for key, title in (("hardware_at_start", "Hardware when the job started"), ("hardware_at_resume", "Hardware at the last resume")):
            snap = meta.get(key)
            if not snap:
                continue
            lines += [f"## {title}", ""]
            if snap.get("loaded"):
                lines.append(f"- Already loaded: {snap['loaded']} ({origin(snap['loaded_by'])}). It was used first.")
            else:
                lines.append("- No model was loaded.")
            if snap.get("gpu_used_mb") is not None:
                lines.append(f"- GPU memory in use (MB): {snap['gpu_used_mb']}")
            if snap.get("ram_available_mb") is not None:
                lines.append(f"- RAM available (MB): {snap['ram_available_mb']}")
            lines += [f"- Note: {note}" for note in snap.get("notes") or []]
            lines.append("")
        if tasks:
            lines += ["## Tasks", "", "| Task | Type | Author | Second pass | Rounds | Result |", "|---|---|---|---|---|---|"]
            for t in tasks:
                lines.append(
                    f"| {t['id']}: {t['title']} | {t['type']} | {t['author']} | {t['reviewer']} | {t['round']} | {t['stage']} |"
                )
            lines.append("")
        for t in tasks:
            lines += [f"### {t['id']}: {t['title']} ({t['stage']})", ""]
            relation = self.router.relation(t["author"], t["reviewer"])
            if relation:
                lines.append(f"- Warning: second pass was {relation}, so it is weaker than a cross-family review.")
            for note in t.get("notes") or []:
                lines.append(f"- Note: {note}")
            findings = t.get("findings") or []
            if t.get("reviewed_round"):
                lines.append(f"- Review: {len(findings)} finding(s). {t.get('review_summary', '')}".rstrip())
                for f in findings:
                    lines.append(f"  - [{f['severity']}] {f.get('location') or 'general'}: {f['issue']}")
            elif t["stage"] in SETTLED:
                lines.append("- Review: none (this result was not reviewed).")
            if t["stage"] in SETTLED:
                changed = t.get("diff_lines", 0)
                lines.append(
                    f"- Second-pass changes: see tasks/{t['id']}/second-pass.diff ({changed} diff lines)"
                    if changed
                    else "- Second-pass changes: none"
                )
                lines.append(f"- Files: {', '.join(sorted(t['files'])) or '(none)'}")
            if t.get("check_report"):
                lines += ["- Check output:", "", "```", t["check_report"], "```"]
            lines.append("")
        used = [self.cfg.routing.scoper] + [t[r] for t in tasks for r in ("author", "reviewer") if t[r]]
        used += [s["model"] for s in self.store.steps(self.job_id)]
        used += (meta.get("gate") or {}).get("needed", [])
        used += [e["detail"].get("model") for e in events if e["kind"] == "verified"]
        used = [m for m in dict.fromkeys(used) if m in self.cfg.models]
        if self.cfg.verification.mode != "off" and used:
            lines += ["## Evidence that the models work", "", "| Model | Context | Evidence | Checks | Load | Speed |", "|---|---|---|---|---|---|"]
            notes = []
            for model_id in used:
                state, why = self.sup.evidence.status(self.cfg.models[model_id])
                record = self.sup.evidence.get(model_id) or {}
                marks = ", ".join(f"{name} {'ok' if c['ok'] else 'FAILED'}" for name, c in (record.get("checks") or {}).items())
                load = f"{record['load_seconds']:g}s" if record.get("load_seconds") is not None else "-"
                speed = f"{record['chars_per_s']:g} chars/s" if record.get("chars_per_s") else "-"
                tuned = self.sup.tuned.valid(self.cfg.models[model_id]) if self.cfg.models[model_id].auto_context else None
                context = f"{self.cfg.models[model_id].context or '?'} tokens" + (f" ({tuned['source']})" if tuned else "")
                lines.append(f"| {model_id} | {context} | {state}: {why} | {marks or '-'} | {load} | {speed} |")
                notes += [f"- {model_id}: {w}" for w in record.get("warnings") or []]
                notes += [f"- {model_id}: {name} failed: {c['detail']}" for name, c in (record.get("checks") or {}).items() if not c["ok"]]
            lines += [""] + notes + ([""] if notes else [])
        final = meta.get("final_checks") or {}
        if final.get("ran"):
            lines += ["## Final checks", "", "Passed." if final["ok"] else "FAILED.", "", "```", final["report"], "```", ""]
        loads = [e for e in events if e["kind"] == "load_ok"]
        failed = [e for e in events if e["kind"] == "load_failed"]
        lines += ["## Engine activity", ""]
        lines.append(
            f"- Model loads: {len(loads)} succeeded "
            f"({sum(e['detail'].get('seconds', 0) for e in loads):.0f}s in total), {len(failed)} failed"
        )
        for e in events:
            d = e["detail"]
            if e["kind"] == "load_failed":
                lines.append(f"  - load failed: {d.get('model')} attempt {d.get('attempt')}: {str(d.get('error'))[:300]}")
            elif e["kind"] == "model_unavailable":
                lines.append(f"  - gave up on {d.get('model')}: {str(d.get('reason'))[:300]}")
        lines += ["", "## Output", "", f"The finished files are in `{self.ws}`.", ""]
        (self.dir / "REPORT.md").write_text("\n".join(lines), encoding="utf-8")
        result = {
            "job": self.job_id,
            "status": status,
            "workspace": str(self.ws),
            "report": str(self.dir / "REPORT.md"),
            "final_checks": final,
            "tasks": [
                {
                    k: t.get(k)
                    for k in ("id", "title", "type", "stage", "round", "author", "reviewer", "notes", "findings")
                }
                | {"files": sorted(t["files"])}
                for t in tasks
            ],
        }
        (self.dir / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
