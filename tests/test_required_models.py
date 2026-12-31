"""Required-model collection for stale AI block retirement (issue #306), through the production quota gate.

Offline: the managed runtime record, the managed config and the OpenCode session API are fixtures. The adapter is a
real ProbeAdapter whose read-only API calls are answered in memory. No process, provider or network.
"""
import contextlib
import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import controller_db as cdb  # noqa: E402
import controller_quota  # noqa: E402
import opencode_probe  # noqa: E402
import managed_runtime  # noqa: E402
import agent_roles  # noqa: E402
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
                for role in agent_roles.ROLES:
                    tx.set_role_model(role, model, variant)
        finally:
            store.close()

    def reset_state(self):
        """A fresh database and fake API for one case, so table rows never share sessions or executions."""
        self.tmp_db = Path(tempfile.mkdtemp(dir=self.tmp.name))
        self.state = self.tmp_db / "state"
        self.state.mkdir(mode=0o700)
        self.db = cdb.register_project(self.state, "alpha", "example-owner/alpha", "/home/example/alpha")
        self.api = Api()
        self.adapter = ProbeAdapter("opencode", self.state, [Path("/home/example/alpha")])
        self.adapter._api = self.api.api
        self.adapter._request = self.api.request
        self.set_roles("provider/model-new", None)

    def collect(self, *, applied=True, managed=None, config=None, rows=None, paid=NEW, providers_pending=False,
                loaded_sha256=None):
        """required_models with every external source a fixture: a live runtime serving the current rows (or not).

        The controller "loaded" the config.json it writes here, unless loaded_sha256 names another digest (a changed
        file on disk). The default is the digest of exactly what was written.
        """
        doc = self.config if config is None else config
        managed_doc = self.managed if managed is None else managed
        current = storage.read_role_models_checked(self.db) if rows is None else rows
        served = managed_runtime.roles_digest(current) if applied else "stale"
        record = {"pid": 1, "started": 1, "roles_sha256": served, "providers_sha256": "p"}
        raw = json.dumps(doc).encode("utf-8")
        (self.install / "config.json").write_bytes(raw)
        if loaded_sha256 is None:
            loaded_sha256 = hashlib.sha256(raw).hexdigest()
        self.adapter.paid_agent_model = lambda agent, dirs: paid
        loaded = "other" if providers_pending else "p"
        with mock.patch.object(managed_runtime, "live_server_record", return_value=record), \
                mock.patch.object(managed_runtime, "read_managed_config", return_value=(b"", managed_doc)), \
                mock.patch.object(managed_runtime, "providers_digest", return_value=loaded):
            return controller_quota.required_models(self.state, doc, self.adapter, "orchestrator",
                                                    [Path("/home/example/alpha")], self.install / "config.json",
                                                    loaded_sha256)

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
        # Each source names its own model, so removing any one source from the union changes the exact set.
        store = storage.Store(self.db)
        try:
            with store.write() as tx:
                tx.set_role_model("fixer", "provider/model-role", None)
        finally:
            store.close()
        managed = {"model": "provider/model-managed"}
        config = dict(self.config, release_decision_model="provider/model-release")
        self.api.add("ses_root", model=NEW, outcome="succeeded")
        self.execution("ses_root")
        paid = ("provider", "model-paid", "default")
        self.assertEqual(self.collect(managed=managed, config=config, paid=paid),
                         {NEW, ("provider", "model-role", "default"), ("provider", "model-managed", "default"),
                          paid, ("provider", "model-release", "default")})

    def test_a_blank_managed_default_is_no_default_so_an_unknown_session_model_fails_closed(self):
        # Blank managed default (review item 2, quota site): the runtime has no default, so a running session whose model
        # cannot be read must make the walk fail closed (None). `bool('  ')` is True, which would wrongly count a default.
        self.set_roles("provider/model-new", None)
        store = storage.Store(self.db)
        try:
            with store.write() as tx:
                tx.set_role_model("orchestrator", None, None)
        finally:
            store.close()
        self.api.add("ses_unknown", model=None, outcome=None)
        self.execution("ses_unknown")
        self.assertIsNone(self.collect(managed={"model": "   "}, config=self.config, paid=NEW))

    def test_a_padded_managed_default_is_the_stripped_default_for_quota_identities(self):
        # Padded default (review item 2, quota sites): the runtime starts with the stripped value, so the quota identity
        # must be the stripped provider/model, not a split of the raw padded string.
        managed = {"model": " provider/model-padded "}
        identities = self.collect(managed=managed, config=self.config, paid=NEW)
        self.assertTrue({("provider", "model-padded", "default")} <= identities, identities)

    def test_role_still_referencing_the_obsolete_model_retains_it(self):
        # Only one non-orchestrator role names OLD: no other source (orchestrator, managed, paid, release) supplies it.
        store = storage.Store(self.db)
        try:
            with store.write() as tx:
                tx.set_role_model("fixer", "provider/model-old", None)
        finally:
            store.close()
        self.api.add("ses_root", model=NEW)
        self.execution("ses_root")
        self.assertIn(OLD, self.collect())
        # The orchestrator row alone names OLD. The release model is set to another model and the paid agent is on a
        # third, so no fallback (release decision, default paid agent) can supply OLD: only the role row does.
        with self.subTest("orchestrator row alone names the obsolete model"):
            store = storage.Store(self.db)
            try:
                with store.write() as tx:
                    tx.set_role_model("fixer", "provider/model-new", None)
                    tx.set_role_model("orchestrator", "provider/model-old", None)
            finally:
                store.close()
            config = dict(self.config, release_decision_model="provider/model-release")
            required = self.collect(config=config, paid=("provider", "model-paid", "default"))
            self.assertIn(OLD, required, "the orchestrator role row keeps OLD")

    def test_outstanding_task_on_the_old_model_retains_it(self):
        self.api.add("ses_root", model=OLD, outcome="failed")
        self.execution("ses_root")
        self.assertIn(OLD, self.collect())

    def test_failed_finished_child_on_the_old_model_does_not_keep_it(self):
        self.api.add("ses_root", model=NEW)
        self.api.add("ses_child", "ses_root", model=OLD, outcome="failed")
        self.execution("ses_root")
        self.assertNotIn(OLD, self.collect())

    def test_finished_child_without_outcome_is_history_but_running_or_unrun_children_keep_their_model(self):
        # Finding 1: idle time with no outcome is completed (OMO task_status and guard_settlement agree). A child that never
        # ran has no idle time, and a child still busy (busy newer than idle) or with a pending inbox item is in flight.
        cases = {
            "completed without outcome": (dict(time={"idle": 5}), False),
            "completed, idle recorded with busy": (dict(time={"busy": 2, "idle": 5}), False),
            "never ran (no time block)": (dict(), True),
            "running (active)": (dict(time={"idle": 5}, active=True), True),
            "busy newer than idle": (dict(time={"busy": 9, "idle": 5}), True),
            "zero idle time": (dict(time={"idle": 0}), True),
            "completed with pending inbox": (dict(time={"idle": 5}, inbox=[{"id": "m"}]), True),
            # An interrupted child is not history: its orchestrator can continue it by sessionID (OMO subagent continuation), on its
            # persisted model. Idle time never finishes it, so this row fails on a rule that finishes any idle child.
            "interrupted, idle recorded": (dict(time={"busy": 10, "idle": 20}, outcome="interrupted"), True),
        }
        for name, (shape, keeps) in cases.items():
            with self.subTest(case=name):
                self.reset_state()
                active = {"ses_child": 1} if shape.get("active") else {}
                self.adapter._active = lambda active=active: active
                self.api.add("ses_root", model=NEW, outcome=None)
                row = self.api.add("ses_child", "ses_root", model=OLD, outcome=shape.get("outcome"),
                                   inbox=shape.get("inbox"))
                if "time" in shape:
                    row["time"] = shape["time"]
                self.execution("ses_root")
                self.assertEqual(OLD in self.collect(), keeps)
                self.assertIn(NEW, self.collect())

    def test_finished_child_with_a_malformed_model_does_not_make_the_walk_fail(self):
        # The skip reads its row model without raising: a finished child whose model is malformed is history, so the
        # answer stays the set (not None), exactly as before the skip existed.
        self.api.add("ses_root", model=NEW, outcome=None)
        self.api.add("ses_child", "ses_root", model=OLD, outcome="failed")
        self.api.sessions["ses_child"]["model"] = {"providerID": " ", "id": "model-old", "variant": "default"}
        self.execution("ses_root")
        self.assertEqual(self.collect(), {NEW})

    def test_child_on_a_required_model_is_still_expanded_for_its_obsolete_grandchild(self):
        # The skip for a child whose row model is already required must not stop the walk: its in-flight grandchild on
        # the obsolete model still keeps that model.
        self.api.add("ses_root", model=NEW, outcome=None)
        self.api.add("ses_child", "ses_root", model=NEW, outcome="succeeded")
        self.api.add("ses_grand", "ses_child", model=OLD, outcome=None)
        self.adapter._active = lambda: {"ses_grand": 1}
        self.execution("ses_root")
        self.assertIn(OLD, self.collect())

    def test_walk_cap_or_deadline_retains_everything_never_a_partial_set(self):
        # A walk that reaches a bound answers None (retain), not the part it read before the bound.
        self.api.add("ses_root", model=NEW, outcome=None)
        self.api.add("ses_child", "ses_root", model=OLD, outcome=None)
        self.execution("ses_root")
        self.assertIsNotNone(self.collect(), "control: the unbounded walk answers")
        with mock.patch.object(opencode_probe, "TREE_NODE_CAP", 1):
            self.assertIsNone(self.collect(), "node cap reached")
        with mock.patch.object(opencode_probe, "TREE_PAGE_CAP", 1):
            endless = self.api.api

            def never_last_page(method, path, body=None, *, empty=False):
                # Full pages that always name a next cursor: a short page would end the walk, a full one must not.
                if "/api/session?parentID=" in path:
                    return {"data": [self.api.sessions["ses_child"]] * opencode_probe._CHILD_PAGE,
                            "cursor": {"next": "more"}}
                return endless(method, path, body, empty=empty)

            self.adapter._api = never_last_page
            self.assertIsNone(self.collect(), "page cap reached")
        # The walk's deadline passes while it runs: the clock is past it once the root has been expanded, so the walk's
        # own check before the next expansion refuses, and the collector answers None, not the part read so far.
        clock = {"now": 0.0}

        def expand_then_expire(method, path, body=None, *, empty=False):
            if "/api/session?parentID=" in path:
                clock["now"] = opencode_probe.TREE_DEADLINE_SECONDS + 1.0
            return self.api.api(method, path, body, empty=empty)

        self.adapter._api = expand_then_expire
        with mock.patch.object(opencode_probe.time, "monotonic", side_effect=lambda: clock["now"]):
            self.assertIsNone(self.collect(), "deadline passed mid-walk")

    def test_unreleased_execution_of_a_disabled_project_keeps_its_model_and_a_removed_one_does_not(self):
        # Outstanding work counts for every project not removed, disabled included: a disabled project's unreleased
        # execution can still resume on its stored model. A removed project's execution is history, not outstanding.
        for name, repo in (("beta", "example-owner/beta"), ("gamma", "example-owner/gamma")):
            store = storage.Store(self.db)
            try:
                with store.write() as tx:
                    storage.sync_projects(tx, {"projects": [{"name": name, "repo": repo,
                                                             "directory": f"/home/example/{name}"}]})
            finally:
                store.close()
        store = storage.Store(self.db)
        try:
            with store.write() as tx:
                for name in ("beta", "gamma"):
                    tx.save_checkpoint(name, {"kind": "issue", "number": 1, "url": "", "phase": "code"})
                    tx.create_marker(name, {"title": f"{name} code #1", "session_id": f"ses_{name}",
                                            "status": "running", "started": 1000.0, "pid": 1,
                                            "model": "provider/model-old"})
                tx.retire_project("gamma", now=1.0)
        finally:
            store.close()
        self.api.add("ses_alpha", model=NEW, outcome="succeeded")
        self.execution("ses_alpha")
        self.api.add("ses_beta", model=NEW, outcome="succeeded")
        self.api.add("ses_gamma", model=NEW, outcome="succeeded")
        self.assertIn(OLD, self.collect(), "the disabled project's unreleased execution keeps its model")
        # Retire the disabled project too: OLD can then come only from the removed project's stored marker, which must not
        # count. The answer is a set, never None (a None would hide the check).
        store = storage.Store(self.db)
        try:
            with store.write() as tx:
                tx.retire_project("beta", now=1.0)
        finally:
            store.close()
        only_removed = self.collect()
        self.assertIsNotNone(only_removed, "the collector answers a set")
        self.assertNotIn(OLD, only_removed, "a removed project's stored model is not outstanding work")
        removed = storage.Store(self.db, readonly=True)
        try:
            self.assertEqual(sorted(removed.unreleased_executions()), [("ses_alpha", None)],
                             "removed projects' executions are not outstanding work")
        finally:
            removed.close()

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
            "config.json changed since load": dict(loaded_sha256="0" * 64),
        }
        for name, kwargs in cases.items():
            with self.subTest(case=name):
                self.assertIsNone(self.collect(**kwargs))

    def test_session_api_failures_return_none(self):
        self.api.add("ses_root", model=NEW)
        self.execution("ses_root")
        self.adapter._api = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("API unavailable"))
        self.assertIsNone(self.collect())

    def test_sessionless_unreleased_execution_returns_none(self):
        self.execution(None)
        self.assertIsNone(self.collect())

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

    def test_two_model_incident_retires_after_apply_and_survives_a_restart(self):
        # #306 incident through the production gate: quota_gate builds the coordinator, its real required_models wiring
        # and its real config digest (read from the loaded config.json on disk). NEW passed, OLD still blocks, the
        # outstanding root's tree holds a failed OLD child. The obsolete block retires, the remaining model clears it,
        # and a restart through quota_gate keeps both.
        self.api.add("ses_root", model=NEW, outcome=None)
        self.api.add("ses_child", "ses_root", model=OLD, outcome="failed")
        self.execution("ses_root")
        raw = json.dumps(self.config).encode("utf-8")
        (self.install / "config.json").write_bytes(raw)
        loaded_sha256 = hashlib.sha256(raw).hexdigest()
        record = {"pid": 1, "started": 1, "roles_sha256": managed_runtime.roles_digest(
            storage.read_role_models_checked(self.db)), "providers_sha256": "p"}
        gate_patches = [
            mock.patch.object(ProbeAdapter, "_api", lambda adapter, *a, **k: self.api.api(*a, **k)),
            mock.patch.object(ProbeAdapter, "_request", lambda adapter, *a, **k: self.api.request(*a, **k)),
            mock.patch.object(ProbeAdapter, "_active", lambda adapter: {}),
            mock.patch.object(ProbeAdapter, "paid_agent_model", lambda adapter, agent, dirs: NEW),
            mock.patch.object(controller_quota.controller_config, "resolve_opencode", return_value="opencode"),
            mock.patch.object(managed_runtime, "live_server_record", return_value=record),
            mock.patch.object(managed_runtime, "read_managed_config", return_value=(b"", self.managed)),
            mock.patch.object(managed_runtime, "providers_digest", return_value="p"),
        ]
        workers = [dict(PROJECT, name="alpha", directory="/home/example/alpha")]
        with contextlib.ExitStack() as stack:
            for patch in gate_patches:
                stack.enter_context(patch)
            quota, _adapter = controller_quota.quota_gate(self.state, self.config, workers, threading.Lock(),
                                                         self.install / "config.json", loaded_sha256)
            quota.report_failures("project:alpha", [{"model": OLD, "terminal_id": "idle-old"},
                                                    {"model": NEW, "terminal_id": "idle-new"}])
            probe = _SingleModelProbe(NEW)
            self.assertEqual(quota.tick(probe), "submitted")
            self.assertEqual([sub[0] for sub in probe.submissions], [NEW], "obsolete OLD is never probed")
            probe.finish_succeeded()
            self.assertEqual(quota.tick(probe), "cleared")
            self.assertFalse(quota.blocked())
            # Restart: a fresh quota_gate on the same database and the same loaded config keeps the gate open.
            restarted, _adapter = controller_quota.quota_gate(self.state, self.config, workers, threading.Lock(),
                                                             self.install / "config.json", loaded_sha256)
            self.assertFalse(restarted.blocked())
            self.assertEqual(restarted.models(), [])
            self.assertEqual(restarted.tick(_SingleModelProbe(NEW)), "clear")
            # A retired block stays retired: replaying the same old failure report creates no generation, and only a new
            # OLD failure blocks again (a new terminal identity).
            self.assertFalse(restarted.report_failures("project:alpha", [{"model": OLD, "terminal_id": "idle-old"},
                                                                         {"model": NEW, "terminal_id": "idle-new"}]))
            self.assertFalse(restarted.blocked())
            self.assertTrue(restarted.report_failures("project:alpha", [{"model": OLD, "terminal_id": "idle-old-2"}]))
            self.assertTrue(restarted.blocked())
            self.assertIn(OLD, restarted.models())
