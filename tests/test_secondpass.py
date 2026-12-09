"""End-to-end tests against the mock engine: real subprocesses, real HTTP, real swaps.

Run from the repo root:  python -m unittest discover -s tests -v
"""
import json
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from secondpass import checks, client, parse  # noqa: E402
from secondpass.config import ConfigError, load  # noqa: E402
from secondpass.evidence import Evidence  # noqa: E402
from secondpass.pipeline import Pipeline, reset_for_retry  # noqa: E402
from secondpass.router import Router  # noqa: E402
from secondpass.store import Store  # noqa: E402
from secondpass.supervisor import Supervisor  # noqa: E402

MOCK = ROOT / "tools" / "mock_engine.py"
sys.path.insert(0, str(ROOT / "tools"))
import mock_engine  # noqa: E402

FINAL_CHECK = f"{sys.executable} -c \"import fizzbuzz; assert fizzbuzz.fizzbuzz(15) == 'FizzBuzz'\""


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def toml_table(d: dict) -> str:
    return "{ " + ", ".join(f"{k} = {json.dumps(v)}" for k, v in d.items()) + " }"


class Rig:
    """Writes a config for a set of mock models and runs jobs against it."""

    def __init__(self, tmp: str, models: list, scoper: str, run="", release="", routing="", extra="", verification='mode = "off"'):
        self.tmp = Path(tmp)
        start = json.dumps([sys.executable, str(MOCK), "--port", "{port}", "--name", "{id}"])
        text = [
            f'[run]\nstate_dir = "{self.tmp}/state"\npoll_s = 0.1\n{run}\n',
            "[release]\n" + (release if "timeout_s" in release else f"timeout_s = 2\n{release}") + "\n",
            f'[routing]\nscoper = "{scoper}"\n{routing}\n',
            f"[verification]\n{verification}\n",
            f'[engines.mock]\nkind = "process"\nstart_cmd = {start}\nready_timeout_s = 15\nstop_timeout_s = 5\n',
            f'[engines.mocka]\nkind = "process"\napi = "anthropic"\nstart_cmd = {start}\nready_timeout_s = 15\nstop_timeout_s = 5\n',
            f'[engines.custom]\nkind = "process"\nadapter = "examples.custom_adapter:LogReadyEngine"\nstart_cmd = {start}\nready_timeout_s = 15\nstop_timeout_s = 5\n',
        ]
        for m in models:
            text.append(
                "[[models]]\n"
                f'id = "{m["id"]}"\n'
                f'engine = "{m.get("engine", "mock")}"\n'
                f'family = "{m.get("family", m["id"])}"\n'
                f'base_url = "http://127.0.0.1:{free_port()}/v1"\n'
                f'scores = {toml_table(m.get("scores", {"default": 5}))}\n'
                f'args = {json.dumps(m.get("args", []))}\n'
                f'fallback = "{m.get("fallback", "")}"\n'
                f'context_tokens = {json.dumps(m.get("context_tokens", 16384))}\n'
                f'context_max = {m.get("context_max", 0)}\n'
                "stall_timeout_s = 10\n"
            )
        text.append(extra)
        self.path = self.tmp / "rig.toml"
        self.path.write_text("\n".join(text))
        self.cfg = load(self.path)
        self.store = Store(self.cfg.state_dir / "secondpass.db")
        self.log = []

    def new_job(self, checks=None, plan=None) -> str:
        meta = {"checks": checks or [], "plan_only": False}
        if plan:
            meta["plan"] = plan
        return self.store.new_job("Write fizzbuzz and document it.", str(self.path), meta)

    def run(self, job: str) -> str:
        return Pipeline(self.cfg, self.store, job, log=self.log.append).run()

    def events(self, job: str, kind: str) -> list:
        return [e for e in self.store.events(job) if e["kind"] == kind]

    def steps(self, job: str, phase: str, status: str = "done") -> list:
        return [s for s in self.store.steps(job) if s["phase"] == phase and s["status"] == status]

    def workspace(self, job: str) -> Path:
        return self.cfg.state_dir / "jobs" / job / "workspace"

    def cleanup(self) -> None:
        Supervisor(self.cfg, None, None, log=lambda _m: None).unload()
        self.store.close()


VERIFY = 'mode = "before_work"\ncontext_probe = 0.6'
AUTHOR = {"id": "alpha", "family": "a", "scores": {"default": 9}}
REVIEWER = {"id": "beta", "family": "b", "scores": {"default": 5}}
PLAN_DEPS = {
    "tasks": [
        {"id": "one", "title": "First", "spec": "Write one.txt", "outputs": ["one.txt"]},
        {"id": "two", "title": "Second", "spec": "Write two.txt using one.txt", "outputs": ["two.txt"], "depends_on": ["one"]},
    ]
}


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.rigs = []

    def tearDown(self):
        for rig in self.rigs:
            rig.cleanup()
        self._tmp.cleanup()

    def rig(self, models, scoper="beta", **kw) -> Rig:
        rig = Rig(self.tmp, models, scoper, **kw)
        self.rigs.append(rig)
        return rig

    def preload(self, rig, model_id, name=None):
        """Start a model by hand, the way a user might before launching a job."""
        port = urlparse(rig.cfg.models[model_id].url).port
        server = subprocess.Popen(
            [sys.executable, str(MOCK), "--port", str(port), "--name", name or model_id], stdout=subprocess.DEVNULL
        )
        self.addCleanup(lambda: (server.kill(), server.wait()))
        for _ in range(100):
            if client.http_ok(rig.cfg.models[model_id].url + "/models"):
                break
            time.sleep(0.05)
        return server

    # ---- models that are already loaded when a job starts ----------------------------

    def test_model_already_serving_is_used_first_and_stopped_only_when_a_switch_needs_it(self):
        rig = self.rig([AUTHOR, REVIEWER])  # the configured scoper is beta
        server = self.preload(rig, "alpha")
        job = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(job), "done", rig.log)
        start = rig.store.job(job)["meta"]["hardware_at_start"]
        self.assertEqual((start["loaded"], start["loaded_by"]), ("alpha", "outside secondpass"))
        self.assertEqual(rig.steps(job, "scope")[0]["model"], "alpha", "the loaded model should do the scoping")
        # alpha was already there, so the whole job needs one load instead of three
        self.assertEqual([e["detail"]["model"] for e in rig.events(job, "load_ok")], ["beta"])
        self.assertIsNotNone(server.wait(timeout=10), "alpha had to be stopped to make room for beta")
        report = (rig.cfg.state_dir / "jobs" / job / "REPORT.md").read_text()
        self.assertIn("Already loaded: alpha (started outside secondpass)", report)
        self.assertEqual((rig.workspace(job) / "fizzbuzz.py").read_text(), mock_engine.GOOD)

    def test_configured_scoper_wins_when_it_scores_higher_for_scoping(self):
        rig = self.rig([dict(AUTHOR, scores={"default": 9, "scope": 2}), dict(REVIEWER, scores={"default": 5, "scope": 8})])
        self.preload(rig, "alpha")
        job = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(job), "done", rig.log)
        self.assertEqual(rig.steps(job, "scope")[0]["model"], "beta")
        self.assertEqual([e["detail"]["model"] for e in rig.events(job, "load_ok")], ["beta", "alpha", "beta"])

    def test_model_already_serving_is_left_running_if_the_job_never_switched(self):
        rig = self.rig([AUTHOR], scoper="alpha", routing="allow_self_review = true")
        server = self.preload(rig, "alpha")
        job = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(job), "done", rig.log)
        self.assertEqual(rig.events(job, "load_ok"), [], "nothing needed loading")
        self.assertIsNone(server.poll(), "a model the user started must be left as it was found")
        self.assertTrue(json.loads((rig.cfg.state_dir / "engine.json").read_text())["foreign"])
        # an explicit unload is the user's own decision, so it does stop it
        sup = Supervisor(rig.cfg, None, None, log=lambda _m: None)
        sup.unload(explicit=True)
        self.assertIsNotNone(server.wait(timeout=10))

    def test_stop_adopted_false_never_stops_the_users_model(self):
        rig = self.rig([AUTHOR, REVIEWER], extra="[discovery]\nstop_adopted = false\n")
        server = self.preload(rig, "alpha")
        job = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(job), "blocked", rig.log)
        self.assertIsNone(server.poll())
        self.assertIn("stop_adopted", rig.events(job, "load_failed")[0]["detail"]["error"])
        for t in rig.store.tasks(job):
            self.assertEqual(t["blocked_from"], "review")
            self.assertTrue(t["files"], "work done on the loaded model is kept")

    def test_address_in_use_by_an_unknown_model_is_reported_and_left_alone(self):
        rig = self.rig([AUTHOR, REVIEWER])
        server = self.preload(rig, "alpha", name="somebody-elses-model")
        snap = Supervisor(rig.cfg, None, None, log=lambda _m: None, manage=False).snapshot()
        self.assertEqual(snap["found_serving"], [])
        self.assertIn("somebody-elses-model", snap["address_in_use"]["alpha"])
        self.assertIsNone(server.poll())

    def test_two_models_serving_at_once_keeps_one_and_stops_the_other_at_the_first_switch(self):
        gamma = {"id": "gamma", "family": "c", "scores": {"default": 1}}
        rig = self.rig([AUTHOR, REVIEWER, gamma])
        keep, stray = self.preload(rig, "alpha"), self.preload(rig, "gamma")
        job = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(job), "done", rig.log)
        start = rig.store.job(job)["meta"]["hardware_at_start"]
        self.assertEqual(start["loaded"], "alpha")
        self.assertTrue(any("also being served: gamma" in n for n in start["notes"]))
        self.assertIsNotNone(keep.wait(timeout=10))
        self.assertIsNotNone(stray.wait(timeout=10))

    def test_hardware_command_only_looks(self):
        rig = self.rig([AUTHOR, REVIEWER])
        server = self.preload(rig, "alpha")
        out = subprocess.run(
            [sys.executable, "-m", "secondpass", "hardware", "--json", "--config", str(rig.path)],
            cwd=ROOT, capture_output=True, text=True, timeout=30,
        )
        snap = json.loads(out.stdout)
        self.assertEqual((snap["loaded"], snap["found_serving"], snap["job_running"]), (None, ["alpha"], False))
        self.assertIsNone(server.poll())
        self.assertFalse((rig.cfg.state_dir / "engine.json").exists())

    def test_shared_daemon_reports_what_it_has_loaded(self):
        port = free_port()
        daemon = subprocess.Popen([sys.executable, str(MOCK), "--port", str(port), "--name", "daemon"], stdout=subprocess.DEVNULL)
        self.addCleanup(lambda: (daemon.kill(), daemon.wait()))
        base = f"http://127.0.0.1:{port}"
        extra = (
            f'[engines.daemon]\nkind = "http"\nbase_url = "{base}/v1"\nready_timeout_s = 15\nloaded_url = "{base}/admin/ps"\n'
            f'load_request = {{ url = "{base}/admin/load", body = {{ model = "{{api_model}}" }} }}\n'
            f'unload_request = {{ url = "{base}/admin/unload", body = {{ model = "{{api_model}}" }} }}\n'
            '[[models]]\nid = "served"\nengine = "daemon"\nfamily = "d"\napi_model = "served:latest"\nscores = { default = 9 }\n'
        )
        rig = self.rig([REVIEWER], extra=extra)
        for _ in range(100):
            if client.http_ok(f"{base}/v1/models"):
                break
            time.sleep(0.05)
        look = lambda: Supervisor(rig.cfg, None, None, log=lambda _m: None, manage=False).snapshot()["found_serving"]
        self.assertEqual(look(), [], "the daemon is up but has nothing loaded")
        import urllib.request
        req = urllib.request.Request(f"{base}/admin/load", data=b'{"model": "served:latest"}', headers={"Content-Type": "application/json"})
        client.OPENER.open(req, timeout=5).read()  # the user loads a model by hand
        self.assertEqual(look(), ["served"])
        job = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(job), "done", rig.log)
        with client.OPENER.open(urllib.request.Request(f"{base}/admin/state"), timeout=5) as resp:
            history = json.loads(resp.read())["history"]
        # secondpass never loaded it (it was there), and unloaded it through the daemon's API to switch
        self.assertEqual(history, [["load", "served:latest"], ["unload", "served:latest"]])

    def test_foreign_gpu_use_is_noted_up_front(self):
        gauge = Path(self.tmp) / "gpu"
        gauge.write_text("11000\n")
        rig = self.rig([AUTHOR, REVIEWER], release=f'timeout_s = 0.3\ngpu_query_cmd = ["cat", "{gauge}"]\ngpu_used_mb_max = 500\n', run="swap_retries = 0")
        job = rig.new_job()
        self.assertEqual(rig.run(job), "blocked", rig.log)
        start = rig.store.job(job)["meta"]["hardware_at_start"]
        self.assertEqual(start["gpu_used_mb"], [11000])
        self.assertTrue(any("something this config does not describe" in n for n in start["notes"]))

    # ---- evidence that the models and their configs work ------------------------------

    def test_gate_gathers_evidence_before_any_task_work_and_later_jobs_reuse_it(self):
        rig = self.rig([AUTHOR, REVIEWER], verification=VERIFY)
        job = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(job), "done", rig.log)
        verified = rig.events(job, "verified")
        self.assertEqual([(e["detail"]["model"], e["detail"]["passed"]) for e in verified], [("beta", True), ("alpha", True)])
        first_task_step = min(s["started"] for s in rig.store.steps(job) if s["phase"] == "draft")
        self.assertTrue(all(e["ts"] < first_task_step for e in verified), "evidence must exist before any task work")
        self.assertEqual(rig.store.job(job)["meta"]["gate"]["lacked_evidence"].keys(), {"alpha"})
        # here the gate cost no extra switch: three loads, as without it
        self.assertEqual([e["detail"]["model"] for e in rig.events(job, "load_ok")], ["beta", "alpha", "beta"])
        evidence = json.loads((rig.cfg.state_dir / "evidence.json").read_text())
        for model_id in ("alpha", "beta"):
            self.assertTrue(evidence[model_id]["passed"])
            self.assertEqual(set(evidence[model_id]["checks"]), {"identity", "json", "files", "context"})
        self.assertIn("released_at", evidence["alpha"], "a clean release after unloading is recorded too")
        self.assertIn("## Evidence that the models work", (rig.cfg.state_dir / "jobs" / job / "REPORT.md").read_text())

        second = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(second), "done", rig.log)
        self.assertEqual(rig.events(second, "verified"), [], "valid evidence is reused, not gathered again")

    def test_model_with_a_smaller_context_than_configured_is_caught_before_it_does_any_work(self):
        gamma = {"id": "gamma", "family": "c", "scores": {"default": 1}}
        rig = self.rig([dict(AUTHOR, args=["--ctx-chars", "6000"], fallback="gamma"), REVIEWER, gamma], verification=VERIFY)
        job = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(job), "done", rig.log)
        record = Evidence(rig.cfg).get("alpha")
        self.assertFalse(record["passed"])
        self.assertEqual([name for name, c in record["checks"].items() if not c["ok"]], ["context"])
        self.assertIn("smaller than 16384 tokens", record["checks"]["context"]["detail"])
        self.assertEqual([s for s in rig.store.steps(job) if s["model"] == "alpha"], [], "alpha must never get real work")
        self.assertEqual({t["author"] for t in rig.store.tasks(job)}, {"gamma"})
        self.assertIn("context failed", (rig.cfg.state_dir / "jobs" / job / "REPORT.md").read_text())

    def test_strict_mode_stops_until_verify_has_been_run(self):
        rig = self.rig([AUTHOR, REVIEWER], verification='mode = "strict"')
        job = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(job), "blocked", rig.log)
        self.assertIn("secondpass verify", rig.store.job(job)["meta"]["note"])
        self.assertEqual(rig.events(job, "load_ok"), [], "nothing may even be loaded without evidence")
        out = subprocess.run(
            [sys.executable, "-m", "secondpass", "verify", "--config", str(rig.path)],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(rig.run(job), "done", rig.log)
        self.assertEqual(rig.events(job, "verified"), [], "the evidence came from the verify command")

    def test_verify_command_reports_a_model_that_cannot_follow_the_output_format(self):
        rig = self.rig([dict(AUTHOR, args=["--bad-json"]), REVIEWER], verification=VERIFY)
        out = subprocess.run(
            [sys.executable, "-m", "secondpass", "verify", "--config", str(rig.path)],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("alpha: failed", out.stdout)
        self.assertIn("json:", out.stdout)
        self.assertIn("beta: valid", out.stdout)

    def test_model_found_already_serving_is_verified_before_it_is_trusted(self):
        rig = self.rig([AUTHOR, REVIEWER], verification=VERIFY)
        self.preload(rig, "alpha")
        job = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(job), "done", rig.log)
        self.assertEqual([e["detail"]["model"] for e in rig.events(job, "verified")], ["alpha", "beta"])
        self.assertEqual(rig.steps(job, "scope")[0]["model"], "alpha")

    def test_evidence_stops_counting_when_the_config_changes_or_it_gets_old(self):
        rig = self.rig([AUTHOR, REVIEWER], verification=VERIFY)
        evidence, model = Evidence(rig.cfg), rig.cfg.models["alpha"]
        self.assertEqual(evidence.status(model)[0], "missing")
        evidence.record(model, True, {"json": {"ok": True, "detail": ""}}, [], {})
        self.assertEqual(evidence.status(model)[0], "valid")
        model.context += 4096
        self.assertEqual(evidence.status(model)[0], "stale", "a different working context needs new evidence")
        model.context -= 4096
        model.args = ["--some-other-quant"]
        self.assertEqual(evidence.status(model)[0], "stale", "a changed launch command invalidates the evidence")
        model.args = []
        self.assertEqual(evidence.status(model)[0], "valid")
        model.engine.version_cmd = ["echo", "engine 2.0"]
        self.assertEqual(Evidence(rig.cfg).status(model)[0], "stale", "an engine upgrade invalidates the evidence")
        model.engine.version_cmd = []
        data = evidence.all()
        data["alpha"]["verified_at"] -= 40 * 86400
        evidence.path.write_text(json.dumps(data))
        self.assertEqual(evidence.status(model)[0], "expired")
        evidence.record(model, False, {"json": {"ok": False, "detail": "bad"}}, [], {})
        self.assertEqual(evidence.status(model)[0], "failed")

    # ---- the largest context the hardware supports -------------------------------------

    def tuned(self, rig, model_id):
        return json.loads((rig.cfg.state_dir / "tuned.json").read_text())[model_id]

    def test_launch_search_finds_the_largest_context_the_hardware_can_hold(self):
        # the "hardware" (the mock) cannot allocate more than 40000 tokens; the config allows up to 65536
        alpha = dict(AUTHOR, context_tokens="auto", context_max=65536, args=["--ctx", "{context}", "--max-ctx", "40000"])
        rig = self.rig([alpha, REVIEWER])
        sup = Supervisor(rig.cfg, None, None, log=rig.log.append)
        model = sup.ensure("alpha")
        self.assertEqual(model.context, 36864, rig.log)  # largest multiple of the 4096 step that fits
        record = self.tuned(rig, "alpha")
        self.assertEqual([(t["context"], t["ok"]) for t in record["trials"]],
                         [(65536, False), (8192, True), (36864, True), (49152, False), (40960, False)])
        self.assertIn("out of memory", record["trials"][0]["detail"])
        self.assertEqual(record["token_counts"], "from the server")
        self.assertIn("36864", model.launch_cmd, "the engine must be left running with the context that was found")
        self.assertTrue(sup._healthy())
        fresh = Supervisor(rig.cfg, None, None, log=rig.log.append)
        self.assertIsNone(fresh.lacks(rig.cfg.models["alpha"]), "the measurement is reused, not repeated")
        self.assertEqual(rig.cfg.models["alpha"].context, 36864)

    def test_context_is_measured_on_the_running_server_when_the_engine_picks_it(self):
        alpha = dict(AUTHOR, context_tokens="auto", args=["--ctx", "30000"])  # no {context}: secondpass cannot choose
        rig = self.rig([alpha, REVIEWER])
        model = Supervisor(rig.cfg, None, None, log=rig.log.append).ensure("alpha")
        self.assertEqual(model.context, 28672, rig.log)
        self.assertTrue(self.tuned(rig, "alpha")["source"].startswith("measured with recall tests"))

    def test_context_reported_by_the_server_is_used_once_a_recall_test_confirms_it(self):
        alpha = dict(AUTHOR, context_tokens="auto", args=["--ctx", "30000", "--report-ctx"])
        rig = self.rig([alpha, REVIEWER])
        model = Supervisor(rig.cfg, None, None, log=rig.log.append).ensure("alpha")
        self.assertEqual(model.context, 30000, rig.log)
        self.assertEqual(len(self.tuned(rig, "alpha")["trials"]), 1)

    def test_silently_truncating_server_without_token_counts_is_measured_with_a_safety_margin(self):
        alpha = dict(AUTHOR, context_tokens="auto", args=["--ctx", "30000", "--truncate", "--no-usage"])
        rig = self.rig([alpha, REVIEWER])
        model = Supervisor(rig.cfg, None, None, log=rig.log.append).ensure("alpha")
        self.assertEqual(model.context, int(28672 * 0.85), rig.log)
        self.assertIn("estimated", self.tuned(rig, "alpha")["source"])

    def test_answers_get_all_the_room_left_in_the_context_and_requests_still_fit(self):
        # both servers reject any request whose prompt plus max_tokens exceeds their context
        rig = self.rig([dict(AUTHOR, args=["--ctx", "16384"]), dict(REVIEWER, args=["--ctx", "16384"])], verification=VERIFY)
        job = rig.new_job(checks=[FINAL_CHECK])
        asked, real_chat = [], client.chat

        def spy(model, messages, *args, **kwargs):
            asked.append(kwargs.get("max_tokens") or client.output_room(model, messages))
            return real_chat(model, messages, *args, **kwargs)

        with mock.patch.object(client, "chat", side_effect=spy):
            self.assertEqual(rig.run(job), "done", rig.log)
        self.assertEqual([s for s in rig.store.steps(job) if s["status"] != "done"], [], "no request may overflow the context")
        self.assertGreater(max(asked), 12000, "a short prompt should leave most of a 16384-token context for the answer")

    def test_job_with_untuned_models_measures_them_once_then_reuses_the_result(self):
        alpha = dict(AUTHOR, context_tokens="auto", context_max=65536, args=["--ctx", "{context}", "--max-ctx", "40000"])
        beta = dict(REVIEWER, context_tokens="auto", args=["--ctx", "30000", "--report-ctx"])
        rig = self.rig([alpha, beta], verification=VERIFY)
        job = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(job), "done", rig.log)
        self.assertEqual({e["detail"]["model"]: e["detail"]["context"] for e in rig.events(job, "tuned")},
                         {"beta": 30000, "alpha": 36864})
        first_task_step = min(s["started"] for s in rig.store.steps(job) if s["phase"] == "draft")
        self.assertTrue(all(e["ts"] < first_task_step for e in rig.events(job, "tuned")))
        self.assertIn("36864 tokens", (rig.cfg.state_dir / "jobs" / job / "REPORT.md").read_text())
        second = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(second), "done", rig.log)
        self.assertEqual(rig.events(second, "tuned") + rig.events(second, "verified"), [])
        self.assertEqual([e["detail"]["context"] for e in rig.events(second, "load_ok")], [30000, 36864, 30000])

    def test_model_that_cannot_run_at_any_context_is_given_up_on(self):
        alpha = dict(AUTHOR, context_tokens="auto", context_max=65536, args=["--ctx", "{context}", "--max-ctx", "1000"], fallback="gamma")
        rig = self.rig([alpha, REVIEWER, {"id": "gamma", "family": "c", "scores": {"default": 1}}])
        job = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(job), "done", rig.log)
        self.assertEqual({t["author"] for t in rig.store.tasks(job)}, {"gamma"})
        self.assertIn("does not run even with a context of 8192", rig.events(job, "model_unavailable")[0]["detail"]["reason"])

    # ---- the rest ----------------------------------------------------------------------

    def test_happy_path_catches_the_bug_and_batches_by_model(self):
        rig = self.rig([AUTHOR, REVIEWER])
        job = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(job), "done", rig.log)
        ws = rig.workspace(job)
        self.assertEqual((ws / "fizzbuzz.py").read_text(), mock_engine.GOOD)
        self.assertTrue((ws / "README.md").is_file())
        tasks = {t["id"]: t for t in rig.store.tasks(job)}
        self.assertEqual((tasks["t1"]["author"], tasks["t1"]["reviewer"]), ("alpha", "beta"))
        self.assertEqual(tasks["t1"]["findings"][0]["severity"], "blocker")  # "critical" was normalised
        self.assertEqual(tasks["t2"]["findings"], [])
        # scope on beta, both drafts on alpha, both reviews on beta: three loads, not five
        self.assertEqual([e["detail"]["model"] for e in rig.events(job, "load_ok")], ["beta", "alpha", "beta"])
        job_dir = rig.cfg.state_dir / "jobs" / job
        self.assertIn("n % 15", (job_dir / "tasks" / "t1" / "second-pass.diff").read_text())
        self.assertIn("**Status:** done", (job_dir / "REPORT.md").read_text())
        self.assertEqual(json.loads((job_dir / "result.json").read_text())["status"], "done")
        self.assertFalse((rig.cfg.state_dir / "engine.json").exists(), "model should be unloaded when done")

    def test_dependencies_are_finished_before_dependents_start(self):
        rig = self.rig([AUTHOR, REVIEWER])
        job = rig.new_job(plan=PLAN_DEPS)
        self.assertEqual(rig.run(job), "done", rig.log)
        order = [(s["task_id"], s["phase"]) for s in rig.store.steps(job) if s["status"] == "done"]
        self.assertLess(order.index(("one", "review")), order.index(("two", "draft")))
        self.assertTrue((rig.workspace(job) / "two.txt").is_file())

    def test_failed_load_is_retried(self):
        fail = Path(self.tmp) / "fail"
        fail.write_text("1")
        rig = self.rig([dict(AUTHOR, args=["--fail-file", str(fail)]), REVIEWER])
        job = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(job), "done", rig.log)
        failed = rig.events(job, "load_failed")
        self.assertEqual(len(failed), 1)
        self.assertIn("simulated load failure", failed[0]["detail"]["error"])

    def test_bad_canary_counts_as_a_failed_load(self):
        rig = self.rig([dict(AUTHOR, args=["--bad-canary"], fallback="gamma"), REVIEWER, {"id": "gamma", "family": "c", "scores": {"default": 1}}])
        job = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(job), "done", rig.log)
        self.assertIn("canary", rig.events(job, "load_failed")[0]["detail"]["error"])
        self.assertEqual({t["author"] for t in rig.store.tasks(job)}, {"gamma"})

    def test_fallback_model_takes_over_when_a_model_will_not_load(self):
        fail = Path(self.tmp) / "fail"
        fail.write_text("99")
        rig = self.rig([
            dict(AUTHOR, args=["--fail-file", str(fail)], fallback="gamma"),
            REVIEWER,
            {"id": "gamma", "family": "c", "scores": {"default": 1}},
        ])
        job = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(job), "done", rig.log)
        for t in rig.store.tasks(job):
            self.assertEqual((t["author"], t["reviewer"]), ("gamma", "beta"))
            self.assertTrue(any("author changed from alpha to gamma" in n for n in t["notes"]))

    def test_reviewer_that_will_not_load_blocks_then_resume_finishes_without_redrafting(self):
        fail = Path(self.tmp) / "fail"
        fail.write_text("99")
        rig = self.rig([AUTHOR, dict(REVIEWER, args=["--fail-file", str(fail)])], scoper="alpha")
        job = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(job), "blocked", rig.log)
        for t in rig.store.tasks(job):
            self.assertEqual((t["stage"], t["blocked_from"]), ("blocked", "review"))
            self.assertTrue(t["files"], "the draft must survive the failed switch")
        self.assertEqual(len(rig.steps(job, "draft")), 2)

        fail.write_text("0")  # the engine problem is fixed
        self.assertEqual(reset_for_retry(rig.cfg, rig.store, job), 2)
        self.assertEqual(rig.run(job), "done", rig.log)
        self.assertEqual(len(rig.steps(job, "draft")), 2, "drafts must not be redone")
        self.assertEqual((rig.workspace(job) / "fizzbuzz.py").read_text(), mock_engine.GOOD)

    def test_nothing_loads_then_resume(self):
        fail = Path(self.tmp) / "fail"
        fail.write_text("99")
        rig = self.rig([dict(AUTHOR, args=["--fail-file", str(fail)])], scoper="alpha", routing="allow_self_review = true")
        job = rig.new_job()
        self.assertEqual(rig.run(job), "blocked", rig.log)
        self.assertIn("no model could produce a plan", rig.store.job(job)["meta"]["note"])
        fail.write_text("0")
        self.assertEqual(rig.run(job), "done", rig.log)
        report = (rig.cfg.state_dir / "jobs" / job / "REPORT.md").read_text()
        self.assertIn("self-review", report)

    def test_single_model_without_self_review_is_flagged_not_dropped(self):
        rig = self.rig([AUTHOR], scoper="alpha")
        job = rig.new_job()
        self.assertEqual(rig.run(job), "flagged", rig.log)
        for t in rig.store.tasks(job):
            self.assertEqual(t["flag_kind"], "unreviewed")
        self.assertEqual((rig.workspace(job) / "fizzbuzz.py").read_text(), mock_engine.BAD)

    def test_unusable_output_gets_a_repair_request(self):
        rig = self.rig([dict(AUTHOR, args=["--garbage", "1"]), REVIEWER])
        job = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(job), "done", rig.log)
        self.assertEqual(len(rig.steps(job, "draft", "invalid")), 1)

    def test_engine_crash_mid_job_is_reloaded(self):
        died = Path(self.tmp) / "died"
        rig = self.rig([dict(AUTHOR, args=["--die-file", str(died), "--die-after", "2"]), REVIEWER])
        job = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(job), "done", rig.log)
        self.assertTrue(died.exists())
        self.assertEqual([e["detail"]["model"] for e in rig.events(job, "load_ok")], ["beta", "alpha", "alpha", "beta"])
        self.assertEqual(len(rig.steps(job, "draft", "failed")), 1)

    def test_failing_checks_send_the_task_back_for_a_second_round(self):
        rig = self.rig([AUTHOR, dict(REVIEWER, args=["--lazy"])], extra=f"[checks]\ncode = [{json.dumps(FINAL_CHECK)}]\n")
        job = rig.new_job()
        self.assertEqual(rig.run(job), "done", rig.log)
        tasks = {t["id"]: t for t in rig.store.tasks(job)}
        self.assertEqual((tasks["t1"]["round"], tasks["t2"]["round"]), (2, 1))
        self.assertEqual(len(rig.steps(job, "fix")), 1)
        self.assertEqual((rig.workspace(job) / "fizzbuzz.py").read_text(), mock_engine.GOOD)

    def test_still_failing_after_all_rounds_is_flagged_with_the_work_kept(self):
        rig = self.rig(
            [dict(AUTHOR, args=["--bad-author"]), dict(REVIEWER, args=["--lazy"])],
            extra=f"[checks]\ncode = [{json.dumps(FINAL_CHECK)}]\n",
        )
        job = rig.new_job()
        self.assertEqual(rig.run(job), "flagged", rig.log)
        t1 = rig.store.task(job, "t1")
        self.assertEqual((t1["stage"], t1["flag_kind"], t1["round"]), ("flagged", "checks", 2))
        self.assertTrue((rig.workspace(job) / "fizzbuzz.py").is_file())
        self.assertEqual(rig.store.task(job, "t2")["stage"], "done")

    def test_anthropic_dialect(self):
        rig = self.rig([AUTHOR, dict(REVIEWER, engine="mocka")])
        job = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(job), "done", rig.log)

    def test_custom_adapter_class(self):
        rig = self.rig([dict(AUTHOR, engine="custom"), REVIEWER])
        job = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(job), "done", rig.log)

    def test_http_kind_loads_and_unloads_through_the_servers_own_api(self):
        port = free_port()
        server = subprocess.Popen([sys.executable, str(MOCK), "--port", str(port), "--name", "daemon"])
        self.addCleanup(lambda: (server.kill(), server.wait()))
        base = f"http://127.0.0.1:{port}"
        extra = (
            f'[engines.daemon]\nkind = "http"\nbase_url = "{base}/v1"\nready_timeout_s = 15\n'
            f'load_request = {{ url = "{base}/admin/load", body = {{ model = "{{api_model}}", keep_alive = -1 }} }}\n'
            f'unload_request = {{ url = "{base}/admin/unload", body = {{ model = "{{api_model}}", keep_alive = 0 }} }}\n'
            '[[models]]\nid = "served"\nengine = "daemon"\nfamily = "d"\napi_model = "served:latest"\nscores = { default = 9 }\n'
        )
        rig = self.rig([REVIEWER], extra=extra)
        job = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(job), "done", rig.log)
        import urllib.request
        with client.OPENER.open(urllib.request.Request(f"{base}/admin/state"), timeout=5) as resp:
            history = json.loads(resp.read())["history"]
        self.assertEqual(history, [["load", "served:latest"], ["unload", "served:latest"]])

    def test_hardware_not_released_blocks_the_load(self):
        gauge = Path(self.tmp) / "gpu"
        gauge.write_text("9000\n11000\n")
        rig = self.rig(
            [AUTHOR, REVIEWER],
            release=f'timeout_s = 0.5\ngpu_query_cmd = ["cat", "{gauge}"]\ngpu_used_mb_max = 500\n',
            run="swap_retries = 0",
        )
        job = rig.new_job(checks=[FINAL_CHECK])
        self.assertEqual(rig.run(job), "blocked", rig.log)
        self.assertIn("11000 MB in use", rig.events(job, "load_failed")[0]["detail"]["error"])
        gauge.write_text("120\n90\n")
        self.assertEqual(rig.run(job), "done", rig.log)

    def test_interrupted_run_resumes_from_the_last_step_and_reuses_the_loaded_model(self):
        rig = self.rig([AUTHOR, REVIEWER])
        job = rig.new_job(checks=[FINAL_CHECK])
        real_chat, calls = client.chat, {"n": 0}

        def flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 5:  # canary, scope, canary, draft t1, then draft t2
                raise KeyboardInterrupt
            return real_chat(*args, **kwargs)

        with mock.patch.object(client, "chat", side_effect=flaky):
            with self.assertRaises(KeyboardInterrupt):
                rig.run(job)
        self.assertEqual(rig.store.job(job)["status"], "interrupted")
        self.assertTrue((rig.cfg.state_dir / "engine.json").exists(), "the model stays loaded for the resume")

        self.assertEqual(rig.run(job), "done", rig.log)
        self.assertTrue(any("already loaded; reusing" in line for line in rig.log))
        self.assertEqual([e["detail"]["model"] for e in rig.events(job, "load_ok")], ["beta", "alpha", "beta"])
        self.assertEqual(len(rig.steps(job, "draft")), 2)
        self.assertEqual(len(rig.steps(job, "scope")), 1)


class CliTests(unittest.TestCase):
    def test_detached_run_and_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            rig = Rig(tmp, [AUTHOR, REVIEWER], "beta")
            rig.store.close()
            base = [sys.executable, "-m", "secondpass"]
            out = subprocess.run(
                base + ["run", "Write fizzbuzz and document it.", "--config", str(rig.path), "--check", FINAL_CHECK, "--detach"],
                cwd=ROOT, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(out.returncode, 0, out.stderr)
            job = out.stdout.splitlines()[0].strip()
            waited = subprocess.run(
                base + ["wait", job, "--every", "0.2", "--timeout", "60", "--config", str(rig.path)],
                cwd=ROOT, capture_output=True, text=True, timeout=90,
            )
            self.assertEqual((waited.returncode, waited.stdout.strip()), (0, "done"), waited.stderr)
            res = subprocess.run(base + ["status", job, "--json", "--config", str(rig.path)], cwd=ROOT, capture_output=True, text=True)
            status = json.loads(res.stdout)
            self.assertEqual(status["status"], "done", status)
            self.assertEqual(status["model_loads"], 3)
            doctor = subprocess.run(base + ["doctor", "--swap-test", "--config", str(rig.path)], cwd=ROOT, capture_output=True, text=True, timeout=60)
            self.assertEqual(doctor.returncode, 0, doctor.stdout + doctor.stderr)
            self.assertIn("alpha: valid", doctor.stdout)
            self.assertIn("ok      context", doctor.stdout)


    def test_job_survives_its_output_pipe_closing(self):
        with tempfile.TemporaryDirectory() as tmp:
            rig = Rig(tmp, [AUTHOR, REVIEWER], "beta")
            rig.store.close()
            cmd = f'{sys.executable} -m secondpass run "Write fizzbuzz and document it." --config {rig.path} | head -n 2'
            subprocess.run(cmd, shell=True, cwd=ROOT, capture_output=True, text=True, timeout=90)
            res = subprocess.run(
                [sys.executable, "-m", "secondpass", "status", "--json", "--config", str(rig.path)],
                cwd=ROOT, capture_output=True, text=True,
            )
            self.assertEqual([j["status"] for j in json.loads(res.stdout)], ["done"])


class UnitTests(unittest.TestCase):
    def test_parse_files(self):
        text = "chatter\n<<<FILE a/b.py>>>\n```python\nx = 1\n```\n<<<END FILE>>>\n<<<FILE notes.md>>>\n```\nkept\n```\n<<<END FILE>>>\n<<<NOTES>>>\nhi\n<<<END NOTES>>>"
        files, notes = parse.parse_files(text)
        self.assertEqual(files["a/b.py"], "x = 1\n")
        self.assertEqual(files["notes.md"], "```\nkept\n```\n")
        self.assertEqual(notes, "hi")
        with self.assertRaises(ValueError):
            parse.parse_files("<<<FILE a.py>>>\nx = 1\n")  # cut off
        with self.assertRaises(ValueError):
            parse.parse_files("no files here")

    def test_unsafe_paths_are_refused(self):
        for bad in ("../x", "/etc/passwd", "a/../../b", "~/x", "C:\\x", ".git/config", ""):
            with self.assertRaises(ValueError, msg=bad):
                parse.safe_relpath(bad)
        self.assertEqual(parse.safe_relpath("./src/a.py"), "src/a.py")

    def test_extract_json_and_reasoning(self):
        self.assertEqual(parse.extract_json('see [1] then {"a": {"b": 2}} done'), {"a": {"b": 2}})
        self.assertEqual(parse.extract_json('```json\n{"a": 1}\n```'), {"a": 1})
        with self.assertRaises(ValueError):
            parse.extract_json("nothing")
        self.assertEqual(parse.strip_reasoning("<think>hmm</think>answer"), "answer")
        self.assertEqual(parse.strip_reasoning("hmm</think>answer"), "answer")

    def test_output_room(self):
        with tempfile.TemporaryDirectory() as tmp:
            rig = Rig(tmp, [AUTHOR, REVIEWER], "beta")
            model, prompt = rig.cfg.models["alpha"], [{"role": "user", "content": "x" * 4000}]
            self.assertEqual(model.max_output_tokens, "auto")
            model.context = 100000
            self.assertGreater(client.output_room(model, prompt), 95000)
            model.max_output_tokens = 2000
            self.assertEqual(client.output_room(model, prompt), 2000)
            model.max_output_tokens, model.context = "auto", 1000
            self.assertEqual(client.output_room(model, prompt), 256)
            rig.store.close()

    def test_validate(self):
        schema = {"type": "object", "required": ["a"], "properties": {"a": {"type": "array", "minItems": 1, "items": {"type": "string"}}}}
        self.assertEqual(parse.validate({"a": ["x"]}, schema), [])
        self.assertTrue(parse.validate({"a": []}, schema))
        self.assertTrue(parse.validate({"a": [1]}, schema))
        self.assertTrue(parse.validate({}, schema))

    def test_check_placeholders(self):
        self.assertEqual(checks.expand(["py", "{files:.py}"], ["a.py", "b.md"]), ["py", "a.py"])
        self.assertIsNone(checks.expand(["py", "{files:.py}"], ["b.md"]))
        self.assertEqual(checks.expand("lint {files}", ["a b.py"]), "lint 'a b.py'")

    def test_router_prefers_another_family_and_refuses_self_review_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            rig = Rig(tmp, [AUTHOR, {"id": "alpha2", "family": "a", "scores": {"default": 8}}, REVIEWER], "beta")
            router = Router(rig.cfg)
            self.assertEqual(router.assign("code"), ("alpha", "beta"))
            self.assertEqual(router.pick_reviewer("code", "alpha", exclude={"beta"}), "alpha2")
            self.assertIsNone(router.pick_reviewer("code", "alpha", exclude={"beta", "alpha2"}))
            self.assertEqual(router.relation("alpha", "alpha2"), "same family")
            # a loaded model wins ties (and near-ties within reuse_margin), never a clear gap
            warm = Router(rig.cfg, warm="alpha2")
            self.assertEqual(warm.pick_author("code"), "alpha")
            rig.cfg.routing.reuse_margin = 1.0
            self.assertEqual(warm.pick_author("code"), "alpha2")
            rig.cfg.routing.prefer_loaded = False
            self.assertEqual(warm.pick_author("code"), "alpha")
            rig.store.close()

    def test_config_errors_are_explicit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.toml"
            path.write_text('[engines.e]\nkind = "process"\nbase_url = "http://127.0.0.1:1/v1"\n[[models]]\nid = "m"\nengine = "e"\n')
            with self.assertRaisesRegex(ConfigError, "start_cmd"):
                load(path)
            path.write_text('[engines.e]\nkind = "external"\nbase_url = "http://127.0.0.1:1/v1"\ntypo = 1\n')
            with self.assertRaisesRegex(ConfigError, "unknown key"):
                load(path)
            path.write_text('[engines.e]\nkind = "process"\nbase_url = "http://127.0.0.1:1/v1"\nstart_cmd = ["x", "--ctx", "{context}"]\n'
                            '[[models]]\nid = "m"\nengine = "e"\n')
            with self.assertRaisesRegex(ConfigError, "context_max"):
                load(path)


if __name__ == "__main__":
    unittest.main()
