"""Required-model collection for stale AI block retirement (issue #306), through the production quota gate.

Offline: the managed runtime record, the managed config and the OpenCode session API are fixtures. The adapter is a
real ProbeAdapter whose read-only API calls are answered in memory. No process, provider or network.
"""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import controller_db as cdb  # noqa: E402
import controller_quota  # noqa: E402
import management  # noqa: E402
import managed_runtime  # noqa: E402
import native_agents  # noqa: E402
import storage  # noqa: E402
from opencode_probe import ProbeAdapter  # noqa: E402

OLD = ("provider", "model-old", "default")
NEW = ("provider", "model-new", "default")
PROJECT = {"name": "alpha", "repo": "example-owner/alpha", "directory": "/home/example/alpha"}


class Api:
    """In-memory OpenCode session API. Keys are session ids; a session row has its own parentID and model."""

    def __init__(self):
        self.sessions = {}
        self.children = {}
        self.messages = {}
        self.inbox = {}
        self.active = {}

    def add(self, sid, parent=None, *, model=None, outcome=None, agent="orchestrator", messages=None, inbox=None):
        row = {"id": sid, "parentID": parent, "agent": agent}
        if model is not None:
            row["model"] = {"providerID": model[0], "id": model[1], "variant": model[2]}
        if outcome is not None:
            row["outcome"] = outcome
        self.sessions[sid] = row
        if parent is not None:
            self.children.setdefault(parent, []).append(sid)
        if messages is not None:
            self.messages[sid] = messages
        if inbox is not None:
            self.inbox[sid] = inbox
        return row

    def request(self, method, path, body=None):
        """The adapter's _request: a session GET answers the envelope, a missing one the exact not-found tag."""
        sid = path.split("/api/session/", 1)[1]
        if sid in self.sessions:
            return _Result(0, json.dumps({"data": self.sessions[sid]}))
        return _Result(1, json.dumps({"_tag": "SessionNotFoundError", "sessionID": sid}))

    def api(self, method, path, body=None, *, empty=False):
        """The adapter's _api: active set, child list pages, message pages and the inbox."""
        if path == "/api/session/active":
            return {"data": self.active}
        if path.startswith("/api/session?parentID="):
            parent = path.split("parentID=", 1)[1].split("&", 1)[0]
            rows = [self.sessions[c] for c in self.children.get(parent, [])]
            return {"data": rows, "cursor": {"next": None}}
        if "/message?" in path:
            sid = path.split("/api/session/", 1)[1].split("/message", 1)[0]
            return {"data": self.messages.get(sid, [])}
        if path.endswith("/inbox"):
            sid = path.split("/api/session/", 1)[1][: -len("/inbox")]
            return {"data": self.inbox.get(sid, [])}
        raise AssertionError("unexpected API path " + path)


class _Result:
    def __init__(self, code, stdout):
        self.returncode = code
        self.stdout = stdout


class _SingleModelProbe:
    """A quota adapter that succeeds for one model on the first observation after its submit (no native state)."""

    def __init__(self, model):
        self.model = model
        self.submissions = []
        self.state = {}

    def ensure_session(self, model, session_id):
        self.state.setdefault(session_id, {})

    def reconcile(self, model, session_id, turn_id):
        return self.state.get(session_id, {}).get(turn_id, {"state": "absent"})

    def preflight(self, model, session_id, turn_id):
        return None

    def submit(self, model, session_id, turn_id):
        self.submissions.append((model, session_id, turn_id))
        self.state.setdefault(session_id, {})[turn_id] = {"state": "active"}

    def finish_succeeded(self):
        model, session_id, turn_id = self.submissions[-1]
        self.state[session_id][turn_id] = {"state": "terminal", "outcome": "succeeded",
                                           "response_provider": model[0], "response_model": model[1],
                                           "response_variant": model[2], "response_turn_id": turn_id}


class RequiredModelsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.install = Path(self.tmp.name) / "install"
        self.state = self.install / "state"
        self.state.mkdir(parents=True, mode=0o700)
        self.db = cdb.register_project(self.state, "alpha", "example-owner/alpha", "/home/example/alpha")
        self.adapter = ProbeAdapter("opencode", self.state, [Path("/home/example/alpha")])
        self.api = Api()
        self.adapter._api = self.api.api
        self.adapter._request = self.api.request
        self.adapter._active = lambda: {}
        self.paid = NEW
        self.managed = {"model": "provider/model-new"}
        self.config = {"projects": [PROJECT], "agent": "orchestrator"}
        self.set_roles("provider/model-new", None)

    def set_roles(self, model, variant):
        store = storage.Store(self.db)
        try:
            with store.write() as tx:
                for role in native_agents.ROLES:
                    tx.set_role_model(role, model, variant)
        finally:
            store.close()

    def collect(self, *, applied=True, managed=None, config=None, rows=None, paid=NEW, providers_pending=False):
        """required_models with every external source a fixture: a live runtime serving the current rows (or not)."""
        doc = self.config if config is None else config
        managed_doc = self.managed if managed is None else managed
        current = storage.read_role_models_checked(self.db) if rows is None else rows
        served = managed_runtime.roles_digest(current) if applied else "stale"
        record = {"pid": 1, "started": 1, "roles_sha256": served, "providers_sha256": "p"}
        (self.install / "config.json").write_text(json.dumps(doc), encoding="utf-8")
        self.adapter.paid_agent_model = lambda agent, dirs: paid
        loaded = "other" if providers_pending else "p"
        with mock.patch.object(managed_runtime, "live_server_record", return_value=record), \
                mock.patch.object(managed_runtime, "read_managed_config", return_value=(b"", managed_doc)), \
                mock.patch.object(managed_runtime, "providers_digest", return_value=loaded), \
                mock.patch.object(management, "_json_file", return_value=None):
            return controller_quota.required_models(self.state, doc, self.adapter, "orchestrator",
                                                    [Path("/home/example/alpha")], self.install / "config.json")

    def execution(self, session_id, model=None):
        """An unreleased task execution row, as the wrapper's marker stores it (a stored model is provider/model[#v])."""
        store = storage.Store(self.db)
        try:
            with store.write() as tx:
                tx.save_checkpoint("alpha", {"kind": "issue", "number": 1, "url": "", "phase": "code"})
                tx.create_marker("alpha", {"title": "alpha code #1", "session_id": session_id,
                                           "status": "running", "started": 1000.0, "pid": 1,
                                           **({"model": model} if model else {})})
        finally:
            store.close()

    def test_applied_configuration_collects_roles_managed_paid_and_release_models(self):
        self.api.add("ses_root", model=NEW, outcome="succeeded")
        self.execution("ses_root")
        self.assertEqual(self.collect(), {NEW, ("provider", "model-new", "default")})

    def test_role_still_referencing_the_obsolete_model_retains_it(self):
        self.set_roles("provider/model-old", None)
        self.api.add("ses_root", model=NEW)
        self.execution("ses_root")
        self.assertIn(OLD, self.collect())

    def test_outstanding_task_on_the_old_model_retains_it(self):
        self.api.add("ses_root", model=OLD, outcome="failed")
        self.execution("ses_root")
        self.assertIn(OLD, self.collect())

    def test_failed_finished_child_on_the_old_model_does_not_keep_it(self):
        self.api.add("ses_root", model=NEW)
        self.api.add("ses_child", "ses_root", model=OLD, outcome="failed")
        self.execution("ses_root")
        self.assertNotIn(OLD, self.collect())

    def test_in_flight_child_on_the_old_model_keeps_it(self):
        self.api.add("ses_root", model=NEW)
        self.api.add("ses_child", "ses_root", model=OLD, outcome=None)
        self.execution("ses_root")
        self.assertIn(OLD, self.collect())

    def test_stored_marker_model_is_required_with_its_variant(self):
        self.api.add("ses_root", model=NEW)
        self.execution("ses_root", model="provider/model-old#high")
        self.assertIn(("provider", "model-old", "high"), self.collect())

    def test_unavailable_or_incomplete_inputs_return_none(self):
        self.api.add("ses_root", model=NEW)
        self.execution("ses_root")
        cases = {
            "runtime not applied": dict(applied=False),
            "provider change pending": dict(providers_pending=True),
            "managed config malformed": dict(managed={"agent": {"orchestrator": {"model": 7}}}),
            "managed agent table not an object": dict(managed={"agent": ["x"]}),
            "paid agent unresolved": dict(paid=None),
            "release decision unusable": dict(config={"projects": [PROJECT], "release_decision_model": "nomodel"}),
            "malformed role variant": dict(rows={"orchestrator": {"model": "p/m", "variant": " "}}),
        }
        for name, kwargs in cases.items():
            with self.subTest(case=name):
                self.assertIsNone(self.collect(**kwargs))

    def test_session_api_failures_return_none(self):
        self.api.add("ses_root", model=NEW)
        self.execution("ses_root")
        self.api.sessions.clear()
        self.api.sessions["ses_root"] = {"id": "ses_root", "parentID": None, "agent": "orchestrator"}
        self.api.messages["ses_root"] = [{"type": "user"}]
        self.adapter._api = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("API unavailable"))
        self.assertIsNone(self.collect())

    def test_sessionless_unreleased_execution_returns_none(self):
        self.execution(None)
        self.assertIsNone(self.collect())

    def test_two_model_incident_after_apply_resumes_once_the_remaining_model_passes(self):
        # #306: NEW passed its probe; OLD is blocked by a failure and an outstanding root has a failed OLD child.
        self.api.add("ses_root", model=NEW, outcome=None)
        self.api.add("ses_child", "ses_root", model=OLD, outcome="failed")
        self.execution("ses_root")
        self.assertNotIn(OLD, self.collect())
        self.assertIn(NEW, self.collect())

    def test_drain_or_stop_never_retires_an_obsolete_block(self):
        # allow_mutation() False: the coordinator must leave the obsolete block pending even though nothing requires it.
        self.api.add("ses_root", model=NEW, outcome="succeeded")
        self.execution("ses_root")
        coordinator = controller_quota.quota_coordinator(
            self.state, threading.Lock(), required_models_resolver=lambda: self.collect())
        coordinator.report_failures("project:alpha", [{"model": OLD, "terminal_id": "idle-old"}])
        coordinator.tick(_SingleModelProbe(NEW), allow_mutation=lambda: False)
        self.assertTrue(coordinator.blocked())
        self.assertIn(OLD, coordinator.models())

    def test_quota_gate_retires_obsolete_block_and_clears_after_the_remaining_model_passes(self):
        # The production wiring: quota_gate's coordinator reads this collector on every tick.
        self.api.add("ses_root", model=NEW, outcome=None)
        self.api.add("ses_child", "ses_root", model=OLD, outcome="failed")
        self.execution("ses_root")
        coordinator = controller_quota.quota_coordinator(
            self.state, threading.Lock(), required_models_resolver=lambda: self.collect())
        coordinator.report_failures("project:alpha", [{"model": OLD, "terminal_id": "idle-old"},
                                                      {"model": NEW, "terminal_id": "idle-new"}])
        probe = _SingleModelProbe(NEW)
        self.assertEqual(coordinator.tick(probe), "submitted")
        self.assertEqual([sub[0] for sub in probe.submissions], [NEW], "obsolete OLD is never probed")
        probe.finish_succeeded()
        self.assertEqual(coordinator.tick(probe), "cleared")
        self.assertFalse(coordinator.blocked())
        self.assertEqual(coordinator.models(), [])
