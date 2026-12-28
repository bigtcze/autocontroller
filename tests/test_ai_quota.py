"""Offline tests for shared AI quota coordination and paid-admission locking (state in controller.db)."""
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import isolation  # noqa: E402, F401  (test isolation, issue #303)
import ai_quota  # noqa: E402
import storage  # noqa: E402
from ai_quota import QuotaCoordinator, paid_admission  # noqa: E402


class Store:
    """Quota state in a real controller.db, with the JSON-shaped read/write the assertions use.

    ``write`` takes a state in the ai_quota shape (or a legacy ai-cooldown record) and replaces the quota
    tables through storage.Tx.save_quota, exactly as the importer does. ``read`` returns load_quota.
    """

    def __init__(self, path):
        self.path = Path(path)

    def read(self, path, default=None):
        try:
            store = storage.Store(Path(path), readonly=True)
        except storage.StorageError:
            return default
        try:
            return store.load_quota()
        finally:
            store.close()

    def write(self, path, value):
        path = Path(path)
        if not path.exists():
            storage.create_database(path, origin="fresh")
        state = ai_quota.validate_state(value, legacy_ok=True)
        for record in state.get("models", {}).values():
            # The importer's rule for a pre-feature pending record (storage.import_globals).
            if "pending_sources" not in record and ai_quota._pending(record):
                record["pending_sources"] = [ai_quota.UNKNOWN_PENDING_SOURCE]
        if state.get("legacy_blocked"):
            # save_quota stores the exact {until, failures, recorded_at} record; a seed without failures is the
            # same legacy block the importer would produce from a complete v1.0.0 record.
            legacy = dict(state["legacy"])
            legacy.setdefault("failures", 1)
            legacy.setdefault("recorded_at", legacy.get("until", 0))
            state = {**state, "legacy": legacy}
        store = storage.Store(path)
        try:
            with store.write() as tx:
                tx.save_quota(state)
        finally:
            store.close()


class Adapter:
    def __init__(self):
        self.sessions = {}
        self.submissions = []
        self.ensure_calls = []

    def ensure_session(self, model, session_id):
        self.ensure_calls.append((model, session_id))
        self.sessions.setdefault(session_id, {})

    def reconcile(self, model, session_id, turn_id):
        return self.sessions.get(session_id, {}).get(
            turn_id, {"state": "absent"})

    def preflight(self, model, session_id, turn_id):
        return None

    def submit(self, model, session_id, turn_id):
        self.submissions.append((model, session_id, turn_id))
        self.sessions.setdefault(session_id, {})[turn_id] = {"state": "active"}

    def finish(self, submission, outcome, **evidence):
        model, session_id, turn_id = submission
        self.sessions[session_id][turn_id] = {
            "state": "terminal", "outcome": outcome, **evidence}


class QuotaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "state" / storage.DB_NAME
        self.path.parent.mkdir(parents=True)
        storage.create_database(self.path, origin="fresh")
        self.store = Store(self.path)
        self.lock = threading.Lock()
        self.now = [1000.0]
        self.ids = iter(range(1, 100))

        def session_id():
            return "ses_" + str(next(self.ids))

        def turn_id():
            return "msg_" + str(next(self.ids))

        self.session_id = session_id
        self.turn_id = turn_id
        self.coordinator = QuotaCoordinator(
            self.path, self.lock, clock=lambda: self.now[0], session_id_factory=session_id,
            turn_id_factory=turn_id)
        self.adapter = Adapter()
        self.model = ("provider", "model-a", "default")

    def test_preflight_generation_change_retries_without_post_then_checks_new_scope(self):
        self.coordinator.report_failures("project:alpha", [{"model": self.model, "terminal_id": "idle-1"}])
        coordinator = self.coordinator

        class ReportingAdapter(Adapter):
            reported = False
            scopes = []

            def ensure_session(inner, model, session_id):
                # Capture the route scope actually read by the adapter before preflight runs.
                inner.scopes.append(coordinator.evidence_sources(model))

            def preflight(inner, model, session_id, turn_id):
                # New beta evidence arrives after route reads but before intent persistence.
                if not inner.reported:
                    inner.reported = True
                    coordinator.report_failures("project:beta", [
                        {"model": model, "terminal_id": "idle-2"}])

        adapter = ReportingAdapter()
        self.assertEqual(self.coordinator.tick(adapter), "retry-ready")
        self.assertEqual(adapter.submissions, [], "unchecked generation must not be posted")
        state = self.store.read(self.path)
        key = json.dumps(list(self.model), separators=(",", ":"))
        self.assertEqual(state["models"][key]["generation"], 2)
        self.assertEqual(state["probe"]["generation"], 1,
                         "fresh generation is not adopted by the stale preflight")
        self.assertEqual(state["probe"]["turn_id"], "msg_2",
                         "retry preserves the deterministic turn")
        self.assertEqual(adapter.scopes, [["project:alpha"]],
                         "the first preflight sees only the scope it actually read")

        self.assertEqual(self.coordinator.tick(adapter), "submitted")
        self.assertEqual(adapter.scopes[-1], ["project:alpha", "project:beta"])
        sub = adapter.submissions[-1]
        adapter.finish(sub, "succeeded", response_provider=self.model[0],
                       response_model=self.model[1],
                       response_variant=self.model[2], response_turn_id=sub[2])
        self.assertEqual(self.coordinator.tick(adapter), "cleared")
        self.assertFalse(self.coordinator.blocked())

    def test_unmatchable_pending_source_uses_unknown_scope_and_cannot_clear_stale_probe(self):
        self.coordinator.report_failures("project:alpha", [{"model": self.model, "terminal_id": "idle-1"}])
        coordinator = self.coordinator

        class ReportingAdapter(Adapter):
            reported = False

            def ensure_session(inner, model, session_id):
                if not inner.reported:
                    inner.reported = True
                    coordinator.report_failures("unknown-slot", [
                        {"model": model, "terminal_id": "idle-unknown"}])

        class FailUnknownScopeAdapter(ReportingAdapter):
            def preflight(inner, model, session_id, turn_id):
                scope = coordinator.evidence_sources(model)
                if scope is None or "__unknown_scope__" in scope:
                    raise RuntimeError("unknown pending route scope")

        adapter = FailUnknownScopeAdapter()
        self.assertEqual(self.coordinator.tick(adapter), "uncertain")
        self.assertEqual(adapter.submissions, [])
        scope = self.coordinator.evidence_sources(self.model)
        self.assertEqual(scope, ["project:alpha", "__unknown_scope__"],
                         "unknown marker must retain known pending project obligations")
        self.now[0] += 60
        self.assertEqual(self.coordinator.tick(adapter), "uncertain")
        self.assertEqual(adapter.submissions, [], "unknown route scope is not submitted")
        self.assertTrue(self.coordinator.blocked(), "an unmatchable source cannot be cleared")

    def test_submit_restart_adopts_persisted_session_and_turn(self):
        self.coordinator.report_failures("project:one", [{"model": self.model, "terminal_id": "idle-1"}])
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        first = self.adapter.submissions[-1]
        restarted = QuotaCoordinator(self.path, threading.Lock(), clock=lambda: self.now[0],
                                     session_id_factory=lambda: "ses-new",
                                     turn_id_factory=lambda: "msg-new")
        self.assertEqual(restarted.tick(self.adapter), "active")
        self.assertEqual(self.adapter.submissions, [first])

    def test_uncertain_observation_does_not_duplicate_submission(self):
        self.coordinator.report_failures("project:one", [{"model": self.model, "terminal_id": "idle-1"}])
        class Uncertain(Adapter):
            def reconcile(inner, model, session, turn):
                return {"state": "uncertain"}
        uncertain = Uncertain()
        self.assertEqual(self.coordinator.tick(uncertain), "uncertain")
        self.assertEqual(uncertain.submissions, [])

    def test_absent_after_persisted_submit_intent_resends_same_turn_id(self):
        # Idempotent prompt POST by explicit id: absent + no admitted evidence resends
        # the SAME turn_id, never a new one.
        self.coordinator.report_failures("project:one", [{"model": self.model, "terminal_id": "idle-1"}])
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        first = self.adapter.submissions[-1]
        self.adapter.sessions.clear()  # POST may have been lost; reconcile sees absent.
        self.now[0] += 60
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        self.assertEqual(self.adapter.submissions[-1], first)

    def test_submit_that_raised_once_resubmits_same_turn_after_pacing(self):
        class FlakySubmit(Adapter):
            failures = 1
            def submit(inner, model, session, turn):
                if inner.failures:
                    inner.failures -= 1
                    raise OSError("transport lost before POST")
                super().submit(model, session, turn)
        flaky = FlakySubmit()
        self.coordinator.report_failures("project:one", [{"model": self.model, "terminal_id": "idle-1"}])
        self.assertEqual(self.coordinator.tick(flaky), "uncertain")
        first_turn = self.store.read(self.path)["probe"]["turn_id"]
        self.assertEqual(self.coordinator.tick(flaky), "retry-wait")
        self.now[0] += 60
        self.assertEqual(self.coordinator.tick(flaky), "submitted")
        self.assertEqual(flaky.submissions[-1][2], first_turn)
        self.assertEqual(len(flaky.submissions), 1)

    def test_absent_while_inbox_shows_turn_does_not_resubmit(self):
        self.coordinator.report_failures("project:one", [{"model": self.model, "terminal_id": "idle-1"}])
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        sub = self.adapter.submissions[-1]
        class InboxHasTurn(Adapter):
            def reconcile(inner, model, session, turn):
                return {"state": "uncertain"}
        self.now[0] += 60
        self.assertEqual(self.coordinator.tick(InboxHasTurn()), "uncertain")
        self.assertEqual(self.adapter.submissions, [sub])

    def test_vanished_session_uses_existing_missing_handling(self):
        self.coordinator.report_failures("project:one", [{"model": self.model, "terminal_id": "idle-1"}])
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        class Vanished(Adapter):
            def reconcile(inner, model, session, turn):
                return {"state": "missing"}
        self.assertEqual(self.coordinator.tick(Vanished()), "recreated")

    def test_first_native_missing_ensures_the_persisted_session_id(self):
        class NativeNotFound(Adapter):
            def reconcile(inner, model, session, turn):
                return {"state": "missing"}
        native = NativeNotFound()
        self.coordinator.report_failures("project:one", [{"model": self.model, "terminal_id": "idle-1"}])
        self.assertEqual(self.coordinator.tick(native), "submitted")
        self.assertEqual(native.ensure_calls[0][1], native.submissions[0][1])
        self.assertEqual(native.submissions[0][1], "ses_1")

    def test_confirmed_lost_session_rotates_once_then_re_admits(self):
        class Native(Adapter):
            missing = False
            def reconcile(inner, model, session, turn):
                if inner.missing:
                    return {"state": "missing"}
                return super().reconcile(model, session, turn)
        native = Native()
        self.coordinator.report_failures("project:one", [{"model": self.model, "terminal_id": "idle-1"}])
        self.assertEqual(self.coordinator.tick(native), "submitted")
        old_session = native.submissions[-1][1]
        native.missing = True
        self.assertEqual(self.coordinator.tick(native), "recreated")
        rotated = self.store.read(self.path)["probe"]["session_id"]
        self.assertNotEqual(rotated, old_session)
        native.missing = False
        self.assertEqual(self.coordinator.tick(native), "submitted")
        self.assertEqual(native.submissions[-1][1], rotated)
        self.assertEqual(len(native.submissions), 2)

    def test_ensure_failure_and_drain_do_not_set_submit_intent(self):
        self.coordinator.report_failures("project:one", [{"model": self.model, "terminal_id": "idle-1"}])
        class EnsureFailure(Adapter):
            def ensure_session(inner, model, session):
                raise OSError("read-only ensure failed")
        self.assertEqual(self.coordinator.tick(EnsureFailure()), "uncertain")
        state = self.store.read(self.path)
        self.assertFalse(state["probe"].get("submit_intent", False))

        class DrainAfterEnsure(Adapter):
            def ensure_session(inner, model, session):
                inner.allowed = False
        gate = DrainAfterEnsure()
        gate.allowed = True
        def allowed():
            return gate.allowed
        # First check allows; ensure flips drain; second check prevents POST.
        self.now[0] += 60  # the earlier failed ensure paced the retry by 60 s
        self.assertEqual(self.coordinator.tick(gate, allow_mutation=allowed), "draining")
        self.assertFalse(self.store.read(self.path)["probe"].get("submit_intent", False))
        self.assertEqual(gate.submissions, [])

    def test_different_sources_report_during_probe_stay_pending(self):
        self.coordinator.report_failures("project:one", [{"model": self.model, "terminal_id": "idle-1"}])
        self.coordinator.tick(self.adapter)
        first = self.adapter.submissions[-1]
        self.coordinator.report_failures("project:two", [{"model": self.model, "terminal_id": "idle-2"}])
        self.adapter.finish(first, "succeeded", response_provider=self.model[0],
                            response_model=self.model[1],
                            response_variant=self.model[2], response_turn_id=first[2])
        self.assertEqual(self.coordinator.tick(self.adapter), "cleared")
        self.assertTrue(self.coordinator.blocked())

    def test_repeated_quota_starts_a_fresh_session_and_turn_after_the_first_backoff(self):
        self.coordinator.report_failures("project:one", [{"model": self.model, "terminal_id": "idle-1"}])
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        original = self.adapter.submissions[-1]
        self.adapter.finish(original, "quota")
        self.assertEqual(self.coordinator.tick(self.adapter), "quota-wait")
        self.assertEqual(self.coordinator.tick(self.adapter), "retry-wait")
        self.now[0] += 60  # RETRY_DELAYS[0]: the first confirmed quota failure waits 60 s
        self.assertEqual(self.coordinator.tick(self.adapter), "retry-ready")
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        retried = self.adapter.submissions[-1]
        self.assertNotEqual(retried[1], original[1])
        self.assertNotEqual(retried[2], original[2])

    def test_technical_terminal_uses_bounded_delay_and_fresh_session(self):
        self.coordinator.report_failures("project:one", [{"model": self.model, "terminal_id": "idle-1"}])
        self.coordinator.tick(self.adapter)
        original = self.adapter.submissions[-1]
        self.adapter.finish(original, "other")
        self.assertEqual(self.coordinator.tick(self.adapter), "technical-wait")
        self.assertEqual(self.coordinator.tick(self.adapter), "technical-wait")
        self.now[0] += 60  # RETRY_DELAYS[0]: the first confirmed technical failure waits 60 s
        self.assertEqual(self.coordinator.tick(self.adapter), "retry-ready")
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        retry = self.adapter.submissions[-1]
        self.assertNotEqual(retry[1], original[1])
        self.assertNotEqual(retry[2], original[2])

    def test_coalesces_same_model_serializes_distinct_models(self):
        self.coordinator.report_failures("project:one", [
            {"model": self.model, "terminal_id": "idle-1"},
            {"model": self.model, "terminal_id": "idle-2"},
            {"model": ("provider", "model-b", "default"), "terminal_id": "idle-3"},
        ])
        self.assertEqual(self.coordinator.models(), [self.model, ("provider", "model-b", "default")])
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        first = self.adapter.submissions[-1]
        self.adapter.finish(first, "succeeded", response_provider=self.model[0],
                            response_model=self.model[1],
                            response_variant=self.model[2], response_turn_id=first[2])
        self.assertEqual(self.coordinator.tick(self.adapter), "cleared")
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        self.assertEqual(self.adapter.submissions[-1][0], ("provider", "model-b", "default"))

    def test_stale_success_does_not_clear_newer_failure(self):
        self.coordinator.report_failures("project:one", [{"model": self.model, "terminal_id": "idle-1"}])
        self.coordinator.tick(self.adapter)
        old = self.adapter.submissions[-1]
        self.adapter.finish(old, "succeeded", response_provider=self.model[0],
                            response_model=self.model[1],
                            response_variant=self.model[2], response_turn_id=old[2])
        self.coordinator.report_failures("project:two", [{"model": self.model, "terminal_id": "idle-2"}])
        self.assertEqual(self.coordinator.tick(self.adapter), "cleared")
        self.assertTrue(self.coordinator.blocked())

    def test_repeated_terminal_report_after_clear_does_not_reblock(self):
        self.coordinator.report_failures("project:one", [{"model": self.model, "terminal_id": "idle-1"}])
        self.coordinator.tick(self.adapter)
        sub = self.adapter.submissions[-1]
        self.adapter.finish(sub, "succeeded", response_provider=self.model[0],
                            response_model=self.model[1],
                            response_variant=self.model[2], response_turn_id=sub[2])
        self.coordinator.tick(self.adapter)
        self.assertFalse(self.coordinator.report_failures("project:one", [{"model": self.model, "terminal_id": "idle-1"}]))
        self.assertFalse(self.coordinator.blocked())

    def test_legacy_is_fail_closed_until_explicitly_attributed_report(self):
        self.store.write(self.path, {"until": 1, "recorded_at": 10})
        coord = QuotaCoordinator(self.path, self.lock, clock=lambda: 10000)
        self.assertFalse(self._admission())
        self.assertEqual(coord.tick(self.adapter), "blocked")
        coord.report_failures("project:one", [
            {"model": self.model, "terminal_id": "idle-legacy"}], resolves_legacy=True)
        self.assertTrue(coord.blocked())
        self.assertEqual(coord.tick(self.adapter), "submitted")

    def _legacy_store(self, now=10000):
        self.store.write(self.path, {"until": 1, "recorded_at": 10, "failures": 2})
        return QuotaCoordinator(self.path, self.lock, clock=lambda: now, session_id_factory=self.session_id,
                                turn_id_factory=self.turn_id)

    def test_legacy_owned_evidence_attributes_block_then_probe_must_succeed(self):
        coord = self._legacy_store()
        self.assertFalse(self._admission())
        self.assertTrue(coord.report_failures("project:one", [
            {"model": self.model, "terminal_id": "idle-legacy"}], resolves_legacy=True))
        # Evidence attributed the legacy block to this model; the probe is still pending.
        self.assertEqual(coord.models(), [self.model])
        self.assertFalse(self._admission())
        self.assertEqual(coord.tick(self.adapter), "submitted")
        self.assertEqual(self.adapter.submissions[-1][0], self.model)
        self.assertFalse(self._admission())
        sub = self.adapter.submissions[-1]
        self.adapter.finish(sub, "succeeded", response_provider=self.model[0],
                            response_model=self.model[1],
                            response_variant=self.model[2], response_turn_id=sub[2])
        self.assertEqual(coord.tick(self.adapter), "cleared")
        self.assertFalse(coord.blocked())
        self.assertTrue(self._admission())

    def test_legacy_resolver_model_is_probed_and_cleared_only_after_success(self):
        seen = []
        def resolver():
            seen.append(True)
            return self.model
        self.store.write(self.path, {"until": 1, "recorded_at": 10})
        coord = QuotaCoordinator(self.path, self.lock, clock=lambda: 10000, session_id_factory=self.session_id,
                                 turn_id_factory=self.turn_id, legacy_model_resolver=resolver)
        self.assertEqual(coord.tick(self.adapter), "submitted")
        self.assertEqual(seen, [True])
        self.assertIsNone(coord.evidence_sources(self.model),
                          "legacy fallback has unknown scope and uses the all-enabled fallback")
        self.assertEqual(self.adapter.submissions[-1][0], self.model)
        self.assertTrue(coord.blocked())
        self.assertFalse(self._admission())
        self.adapter.finish(self.adapter.submissions[-1], "quota")
        self.assertEqual(coord.tick(self.adapter), "quota-wait")
        self.assertTrue(coord.blocked())
        sub = self.adapter.submissions[-1]
        self.adapter.finish(sub, "succeeded", response_provider=self.model[0],
                            response_model=self.model[1],
                            response_variant=self.model[2], response_turn_id=sub[2])
        self.assertEqual(coord.tick(self.adapter), "cleared")
        self.assertFalse(coord.blocked())

    def test_legacy_resolver_none_or_raising_stays_blocked_without_probe(self):
        def raising():
            raise RuntimeError("OpenCode unreadable")
        for name, resolver in (("none", lambda: None), ("raise", raising),
                               ("malformed", lambda: ("only-one",)),
                               ("pair", lambda: ("provider", "model-a")),
                               ("blank-variant", lambda: ("provider", "model-a", "  ")),
                               ("empty", lambda: ("", "model-a", "default"))):
            with self.subTest(resolver=name):
                self.store.write(self.path, {"until": 1, "recorded_at": 10})
                self.adapter.submissions.clear()
                coord = QuotaCoordinator(self.path, self.lock, clock=lambda: 10000, session_id_factory=self.session_id,
                                         turn_id_factory=self.turn_id, legacy_model_resolver=resolver)
                self.assertEqual(coord.tick(self.adapter), "blocked")
                self.assertEqual(self.adapter.submissions, [])
                self.assertEqual(self.adapter.ensure_calls, [])
                self.assertTrue(coord.blocked())
                self.assertFalse(self._admission())

    def test_expired_legacy_deadline_alone_never_admits(self):
        self.store.write(self.path, {"until": 1, "recorded_at": 10})
        coord = self._legacy_store(now=10 ** 12)
        self.assertEqual(coord.tick(self.adapter), "blocked")
        self.assertTrue(coord.blocked())
        self.assertFalse(self._admission())
        self.assertEqual(self.adapter.submissions, [])
        self.assertEqual(self.adapter.ensure_calls, [])

    def test_empty_legacy_evidence_never_attributes_the_block(self):
        coord = self._legacy_store()
        self.assertFalse(coord.report_failures("project:one", [], resolves_legacy=True))
        self.assertTrue(coord.blocked())
        self.assertFalse(self._admission())

    def test_legacy_evidence_before_any_probe_does_not_clear_without_probe(self):
        coord = self._legacy_store()
        coord.report_failures("project:one", [
            {"model": self.model, "terminal_id": "idle-legacy"}], resolves_legacy=True)
        self.assertEqual(self.adapter.submissions, [])
        self.assertFalse(self._admission())

    def test_unknown_model_report_blocks_admission(self):
        self.assertTrue(self._admission())
        self.coordinator.report_unresolved("release", "attempt-1", ["idle-no-model"])
        self.assertFalse(self._admission())

    def test_unresolved_block_clears_only_through_resolver_model_probe(self):
        self.coordinator.report_unresolved("project:alpha", "ses_1", ["ses_1"])
        self.assertFalse(self._admission())
        coord = QuotaCoordinator(self.path, self.lock, clock=lambda: self.now[0], session_id_factory=self.session_id,
                                 turn_id_factory=self.turn_id, legacy_model_resolver=lambda: self.model)
        self.assertEqual(coord.tick(self.adapter), "submitted")
        self.assertEqual(self.adapter.submissions[-1][0], self.model)
        self.assertFalse(self._admission(), "admission stays closed until the probe succeeds")
        sub = self.adapter.submissions[-1]
        self.adapter.finish(sub, "succeeded", response_provider=self.model[0],
                            response_model=self.model[1],
                            response_variant=self.model[2], response_turn_id=sub[2])
        self.assertEqual(coord.tick(self.adapter), "cleared")
        self.assertFalse(coord.blocked())
        self.assertTrue(self._admission())

    def test_release_decision_unresolved_is_never_attributed_to_the_development_model(self):
        # Finding 3: the paid agent's model (self.model here) must not clear a release-decision
        # identity whose decision model was never proven.
        self.coordinator.report_unresolved("release-decision:alpha", "ses_1", ["ses_1"])
        coord = QuotaCoordinator(self.path, self.lock, clock=lambda: self.now[0], session_id_factory=self.session_id,
                                 turn_id_factory=self.turn_id, legacy_model_resolver=lambda: self.model)
        self.assertEqual(coord.tick(self.adapter), "blocked")
        self.assertTrue(coord.blocked())
        self.assertFalse(self._admission())
        self.assertEqual(self.adapter.submissions, [], "no probe for the development model")
        self.assertEqual(self.adapter.ensure_calls, [])

    def test_project_observation_and_resolver_record_pending_source_scope(self):
        self.coordinator.report_project_observation("project:observe", "ses_root", [], ["idle"])
        coord = QuotaCoordinator(self.path, self.lock, clock=lambda: self.now[0], session_id_factory=self.session_id,
                                 turn_id_factory=self.turn_id, legacy_model_resolver=lambda: self.model)
        self.assertEqual(coord.tick(self.adapter), "submitted")
        self.assertEqual(coord.evidence_sources(self.model), ["project:observe"])

        release = ("decision-provider", "model-b", "default")
        # Production shares one controller.db: the release slot lives beside the project slots in the same quota state.
        release_coord = QuotaCoordinator(self.path, self.lock, clock=lambda: self.now[0], session_id_factory=self.session_id,
                                         turn_id_factory=self.turn_id,
                                         release_model_resolver=lambda: release)
        release_coord.report_unresolved("release-decision:alpha", "ses_1", ["ses_1"])
        release_adapter = Adapter()
        # tick() is one bounded step and probes the first pending model; the project's pending model can come
        # first, so drive bounded ticks until the release model itself is submitted.
        submitted = []
        for _ in range(16):
            release_coord.tick(release_adapter)
            submitted = [model for model, _sid, _tid in release_adapter.submissions]
            if release in submitted:
                break
            # Each probe completes successfully before the next pending model is probed (the real lifecycle).
            # A successful clear needs the response evidence that matches the probed model and turn.
            for submission in release_adapter.submissions:
                model, sid, tid = submission
                if release_adapter.sessions.get(sid, {}).get(tid, {}).get("state") == "active":
                    release_adapter.finish(submission, "succeeded", response_model=model[1],
                                           response_provider=model[0], response_variant=model[2],
                                           response_turn_id=tid)
        self.assertNotEqual(release, self.model)
        self.assertIn(release, submitted, "the release probe must run against the release decision model")
        self.assertEqual(release_coord.evidence_sources(release), [])

    def test_malformed_variant_cannot_be_attributed_by_paid_or_release_resolver(self):
        identity = "ses_variant/msg_rate_limit"
        self.coordinator.report_project_observation(
            "project:alpha", "ses_variant", [], [], malformed=[identity])
        resolver = QuotaCoordinator(self.path, threading.Lock(), clock=lambda: self.now[0], session_id_factory=self.session_id,
                                   turn_id_factory=self.turn_id,
                                   legacy_model_resolver=lambda: self.model,
                                   release_model_resolver=lambda: self.model)
        resolver._resolve_legacy()
        state = self.store.read(self.path)
        self.assertEqual(state["sources"]["project:alpha"]["malformed"], [identity])
        self.assertNotIn(identity, state.get("unresolved", {}).get("project:alpha", []))
        self.assertEqual(state["models"], {}, "a malformed variant creates no probe generation")
        self.assertTrue(resolver.blocked())
        self.assertFalse(self._admission())

    def test_unverified_scope_marker_retains_legacy_known_project_slots(self):
        self.coordinator.report_failures("project:disabled", [{"model": self.model, "terminal_id": "idle-known"}])
        key = json.dumps(list(self.model), separators=(",", ":"))
        state = self.store.read(self.path)
        state["models"][key].pop("pending_sources")
        self.store.write(self.path, state)
        # A later known source bump on a pre-feature pending record marks old scope unknown.
        self.coordinator.report_failures("project:beta", [{"model": self.model, "terminal_id": "idle-beta"}])
        self.assertEqual(self.coordinator.evidence_sources(self.model),
                         ["project:beta", "__unknown_scope__"])
        self.assertNotEqual(self.coordinator.evidence_sources(self.model), ["project:beta"],
                            "the historical alpha obligation must not be silently forgotten")

    def test_mixed_unknown_and_known_pending_scope_preserves_known_slot(self):
        self.coordinator.report_failures("project:disabled", [{"model": self.model, "terminal_id": "idle-known"}])
        self.coordinator.report_failures("unrecognized-slot", [{"model": self.model, "terminal_id": "idle-unknown"}])
        self.assertEqual(self.coordinator.evidence_sources(self.model),
                         ["project:disabled", "__unknown_scope__"])
        class RouteAdapter(Adapter):
            def ensure_session(inner, model, session_id):
                pass
            def preflight(inner, model, session_id, turn_id):
                roots = {"project:enabled": Path("/enabled")}
                scope = self.coordinator.evidence_sources(model)
                slots = [slot for slot in scope if slot != "__unknown_scope__"]
                if any(slot not in roots for slot in slots):
                    raise RuntimeError("Provider route scope is unavailable")
        self.assertEqual(self.coordinator.tick(RouteAdapter()), "uncertain")
        self.assertTrue(self.coordinator.blocked())

    def test_malformed_variant_marker_survives_default_probe_restart_and_omission(self):
        identity = "ses_variant/msg_rate_limit"
        self.coordinator.report_project_observation(
            "project:alpha", "ses_variant", [], [], malformed=[identity])
        self.assertTrue(self.coordinator.blocked())
        restarted = QuotaCoordinator(self.path, threading.Lock(), clock=lambda: self.now[0], session_id_factory=self.session_id,
                                     turn_id_factory=self.turn_id,
                                     legacy_model_resolver=lambda: self.model)
        self.assertEqual(restarted.tick(self.adapter), "blocked")
        self.assertTrue(restarted.blocked(), "default-model fallback cannot attribute malformed evidence")
        self.assertFalse(self._admission())
        restarted.report_project_observation("project:alpha", "ses_variant", [], [])
        self.assertTrue(restarted.blocked(), "a later omission in the same attempt cannot erase the marker")

    def test_non_default_variant_report_is_probed_under_its_own_identity(self):
        high = ("provider", "model-a", "high")
        self.coordinator.report_failures("project:alpha", [{"model": high, "terminal_id": "idle-high"}])
        self.assertEqual(self.coordinator.models(), [high])
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        self.assertEqual(self.adapter.submissions[-1][0], high)
        sub = self.adapter.submissions[-1]
        # A default-variant success for the same provider/model must not clear the high variant.
        self.adapter.finish(sub, "succeeded", response_provider="provider", response_model="model-a",
                            response_variant="default", response_turn_id=sub[2])
        self.assertEqual(self.coordinator.tick(self.adapter), "uncertain")
        self.assertTrue(self.coordinator.blocked())
        self.adapter.finish(sub, "succeeded", response_provider="provider", response_model="model-a",
                            response_variant="high", response_turn_id=sub[2])
        self.assertEqual(self.coordinator.tick(self.adapter), "cleared")
        self.assertFalse(self.coordinator.blocked())

    def test_mismatched_variant_in_probe_response_never_clears_the_pending_model(self):
        high = ("provider", "model-a", "high")
        self.coordinator.report_failures("project:alpha", [{"model": high, "terminal_id": "idle-high"}])
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        sub = self.adapter.submissions[-1]
        self.adapter.finish(sub, "succeeded", response_provider="provider", response_model="model-a",
                            response_variant="low", response_turn_id=sub[2])
        self.assertEqual(self.coordinator.tick(self.adapter), "uncertain")
        self.assertEqual(self.coordinator.models(), [high])
        self.assertFalse(self._admission())

    def test_legacy_block_is_attributed_to_the_variant_configured_resolver_model(self):
        high = ("provider", "model-a", "high")
        self.store.write(self.path, {"until": 1, "recorded_at": 10})
        coord = QuotaCoordinator(self.path, self.lock, clock=lambda: self.now[0], session_id_factory=self.session_id,
                                 turn_id_factory=self.turn_id, legacy_model_resolver=lambda: high)
        self.assertEqual(coord.tick(self.adapter), "submitted")
        self.assertEqual(self.adapter.submissions[-1][0], high)
        sub = self.adapter.submissions[-1]
        self.adapter.finish(sub, "succeeded", response_provider="provider", response_model="model-a",
                            response_variant="high", response_turn_id=sub[2])
        self.assertEqual(coord.tick(self.adapter), "cleared")
        self.assertFalse(coord.blocked())

    def test_release_resolver_model_B_is_probed_and_paid_model_A_never_is(self):
        # Paid/development model A (self.model) must never be probed for a release identity;
        # the release resolver's own decision model B is the only one that may clear it.
        decision_model = ("decision-provider", "model-b", "default")
        self.coordinator.report_unresolved("release-decision:alpha", "ses_1", ["ses_1"])
        coord = QuotaCoordinator(self.path, self.lock, clock=lambda: self.now[0], session_id_factory=self.session_id,
                                 turn_id_factory=self.turn_id, legacy_model_resolver=lambda: self.model,
                                 release_model_resolver=lambda: decision_model)
        self.assertEqual(coord.tick(self.adapter), "submitted")
        self.assertEqual(self.adapter.submissions[-1][0], decision_model)
        self.assertNotIn(self.model, [sub[0] for sub in self.adapter.submissions])
        self.assertFalse(self._admission())
        sub = self.adapter.submissions[-1]
        self.adapter.finish(sub, "succeeded", response_provider=decision_model[0],
                            response_model=decision_model[1],
                            response_variant=decision_model[2], response_turn_id=sub[2])
        self.assertEqual(coord.tick(self.adapter), "cleared")
        self.assertTrue(self._admission())
        self.assertEqual({sub[0] for sub in self.adapter.submissions}, {decision_model})

    def test_release_resolver_none_keeps_release_block_and_never_probes_paid_model(self):
        self.coordinator.report_unresolved("release-decision:alpha", "ses_1", ["ses_1"])
        coord = QuotaCoordinator(self.path, self.lock, clock=lambda: self.now[0], session_id_factory=self.session_id,
                                 turn_id_factory=self.turn_id, legacy_model_resolver=lambda: self.model,
                                 release_model_resolver=lambda: None)
        self.assertEqual(coord.tick(self.adapter), "blocked")
        self.assertTrue(coord.blocked())
        self.assertFalse(self._admission())
        self.assertEqual(self.adapter.submissions, [])

    def test_evidence_sources_scopes_the_route_check_to_the_projects_holding_the_model(self):
        other = ("other-provider", "model-z", "default")
        self.coordinator.report_failures("project:beta", [{"model": self.model, "terminal_id": "idle-b"}])
        self.coordinator.report_failures("project:alpha", [{"model": other, "terminal_id": "idle-a"}])
        self.assertEqual(self.coordinator.evidence_sources(self.model), ["project:beta"])
        self.assertEqual(self.coordinator.evidence_sources(other), ["project:alpha"])

    def test_historical_cleared_project_does_not_pollute_later_pending_scope_after_reload(self):
        self.coordinator.report_failures("project:alpha", [{"model": self.model, "terminal_id": "idle-alpha"}])
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        first = self.adapter.submissions[-1]
        self.adapter.finish(first, "succeeded", response_provider=self.model[0],
                            response_model=self.model[1],
                            response_variant=self.model[2], response_turn_id=first[2])
        self.assertEqual(self.coordinator.tick(self.adapter), "cleared")
        key = json.dumps(list(self.model), separators=(",", ":"))
        self.assertEqual(self.store.read(self.path)["models"][key]["pending_sources"], [])

        # Restart against the same persisted state; a later generation is owned only by beta.
        restarted = QuotaCoordinator(self.path, threading.Lock(), clock=lambda: self.now[0], session_id_factory=self.session_id,
                                     turn_id_factory=self.turn_id)
        restarted.report_failures("project:beta", [{"model": self.model, "terminal_id": "idle-beta"}])
        self.assertEqual(restarted.evidence_sources(self.model), ["project:beta"])
        self.assertEqual(restarted.tick(self.adapter), "submitted")
        second = self.adapter.submissions[-1]
        self.adapter.finish(second, "succeeded", response_provider=self.model[0],
                            response_model=self.model[1],
                            response_variant=self.model[2], response_turn_id=second[2])
        self.assertEqual(restarted.tick(self.adapter), "cleared")
        self.assertFalse(restarted.blocked())

    def test_same_project_can_remain_pending_for_two_models(self):
        model_b = ("provider", "model-b", "default")
        self.coordinator.report_failures("project:alpha", [{"model": self.model, "terminal_id": "idle-a"}])
        self.coordinator.report_failures("project:alpha", [{"model": model_b, "terminal_id": "idle-b"}])
        self.assertEqual(self.coordinator.evidence_sources(self.model), ["project:alpha"])
        self.assertEqual(self.coordinator.evidence_sources(model_b), ["project:alpha"])

    def test_legacy_fallback_keeps_unknown_scope_when_release_unresolved_exists(self):
        self.store.write(self.path, {
            "schema": 1, "models": {},
            # An unresolved identity always sits on a recorded source (save_quota refuses it otherwise).
            "sources": {"release-decision:alpha": {"reports": [], "seen": []}},
            "unresolved": {"release-decision:alpha": ["ses_decision"]},
            "probe": None, "legacy_blocked": True, "legacy": {"until": 1},
        })
        coord = QuotaCoordinator(self.path, self.lock, clock=lambda: self.now[0], session_id_factory=self.session_id,
                                 turn_id_factory=self.turn_id, legacy_model_resolver=lambda: self.model,
                                 release_model_resolver=lambda: None)
        self.assertEqual(coord.tick(self.adapter), "submitted")
        self.assertIsNone(coord.evidence_sources(self.model),
                          "legacy fallback is unknown even with a separate release unresolved slot")
        state = self.store.read(self.path)
        self.assertFalse(state["legacy_blocked"])
        self.assertEqual(state["unresolved"], {"release-decision:alpha": ["ses_decision"]})

    def test_multiple_pending_project_sources_are_retained_until_success(self):
        self.coordinator.report_failures("project:alpha", [{"model": self.model, "terminal_id": "idle-alpha"}])
        self.coordinator.report_failures("project:beta", [{"model": self.model, "terminal_id": "idle-beta"}])
        self.assertEqual(self.coordinator.evidence_sources(self.model), ["project:alpha", "project:beta"])
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        sub = self.adapter.submissions[-1]
        self.adapter.finish(sub, "succeeded", response_provider=self.model[0],
                            response_model=self.model[1],
                            response_variant=self.model[2], response_turn_id=sub[2])
        self.assertEqual(self.coordinator.tick(self.adapter), "cleared")
        self.assertEqual(self.coordinator.evidence_sources(self.model), None)

    def test_evidence_sources_is_unscoped_when_the_model_has_no_proven_slot(self):
        self.assertIsNone(self.coordinator.evidence_sources(self.model))

    def test_release_only_evidence_has_an_empty_project_scope(self):
        self.coordinator.report_failures("release-decision:alpha", [{"model": self.model, "terminal_id": "ses_1"}])
        self.assertEqual(self.coordinator.evidence_sources(self.model), [])

    def test_configured_release_decision_model_clears_its_unresolved_block_through_probe(self):
        # Operator configured release_decision_model B: the unresolved release identity clears only
        # through B's own probe, and the paid model A is still never probed.
        configured = ("decision-provider", "model-b", "default")
        self.coordinator.report_unresolved("release-decision:alpha", "ses_1", ["ses_1"])
        self.assertEqual(self.coordinator.tick(self.adapter), "blocked", "no configured model: no probe")
        coord = QuotaCoordinator(self.path, self.lock, clock=lambda: self.now[0], session_id_factory=self.session_id,
                                 turn_id_factory=self.turn_id, legacy_model_resolver=lambda: self.model,
                                 release_model_resolver=lambda: configured)
        self.assertEqual(coord.tick(self.adapter), "submitted")
        self.assertEqual({sub[0] for sub in self.adapter.submissions}, {configured})
        self.assertFalse(self._admission())
        sub = self.adapter.submissions[-1]
        self.adapter.finish(sub, "succeeded", response_provider=configured[0],
                            response_model=configured[1],
                            response_variant=configured[2], response_turn_id=sub[2])
        self.assertEqual(coord.tick(self.adapter), "cleared")
        self.assertTrue(self._admission())
        self.assertNotIn(self.model, [s[0] for s in self.adapter.submissions])

    def test_unresolved_block_without_resolver_model_stays_and_never_probes(self):
        self.coordinator.report_unresolved("release-decision:alpha", "ses_1", ["ses_1"])
        for resolver in (lambda: None, lambda: 1 / 0):
            with self.subTest(resolver=resolver):
                coord = QuotaCoordinator(self.path, self.lock, clock=lambda: self.now[0], session_id_factory=self.session_id,
                                         turn_id_factory=self.turn_id, legacy_model_resolver=resolver)
                self.assertEqual(coord.tick(self.adapter), "blocked")
                self.assertTrue(coord.blocked())
                self.assertFalse(self._admission())
        self.assertEqual(self.adapter.submissions, [])
        self.assertEqual(self.adapter.ensure_calls, [])

    def test_unresolved_report_during_in_flight_probe_is_not_cleared_by_its_success(self):
        self.coordinator.report_unresolved("project:alpha", "ses_A", ["ses_A"])
        resolver_coord = QuotaCoordinator(self.path, self.lock, clock=lambda: self.now[0], session_id_factory=self.session_id,
                                          turn_id_factory=self.turn_id, legacy_model_resolver=lambda: self.model)
        self.assertEqual(resolver_coord.tick(self.adapter), "submitted")
        older = self.adapter.submissions[-1]
        # A newer unresolved failure arrives while the probe for the older one is in flight.
        self.coordinator.report_unresolved("project:beta", "ses_B", ["ses_B/msg_idle"])
        self.adapter.finish(older, "succeeded", response_provider=self.model[0],
                            response_model=self.model[1],
                            response_variant=self.model[2], response_turn_id=older[2])
        resolver_coord.tick(self.adapter)
        self.assertEqual(resolver_coord.evidence_sources(self.model), [
            "project:alpha", "project:beta"], "stale success preserves all pending scope")
        self.assertTrue(resolver_coord.blocked(),
                        "a stale success must not clear the newer unresolved failure")
        self.assertFalse(self._admission())
        # The newer evidence gets its own probe, and only that successful probe clears it.
        self.assertEqual(resolver_coord.tick(self.adapter), "submitted")
        newer = self.adapter.submissions[-1]
        self.assertNotEqual(newer[2], older[2])
        self.assertFalse(self._admission())
        self.adapter.finish(newer, "succeeded", response_provider=self.model[0],
                            response_model=self.model[1],
                            response_variant=self.model[2], response_turn_id=newer[2])
        self.assertEqual(resolver_coord.tick(self.adapter), "cleared")
        self.assertFalse(resolver_coord.blocked())

    def test_project_identity_return_after_many_changes_remains_deduplicated(self):
        source, attempt = "project:app", "ses_root"
        self.coordinator.report_project_observation(source, attempt, [], ["old/msg"])
        coord = QuotaCoordinator(self.path, self.lock, clock=lambda: self.now[0], session_id_factory=self.session_id,
                                 turn_id_factory=self.turn_id, legacy_model_resolver=lambda: self.model)
        for index in range(40):
            coord.report_project_observation(source, attempt, [], [f"child-{index}/msg"])
        before = self.store.read(self.path)["models"]
        self.coordinator.report_project_observation(source, attempt, [], ["old/msg"])
        self.assertEqual(self.store.read(self.path)["models"], before)
        self.assertIn("old/msg", self.store.read(self.path)["unresolved"][source])

    def test_project_complete_observations_retain_evidence_across_many_changes(self):
        source, attempt = "project:app", "ses_root"
        coord = self.coordinator
        coord.report_project_observation(source, attempt, [], ["old/msg"])
        for index in range(40):
            coord.report_project_observation(source, attempt, [], [f"child-{index}/msg"])
        coord.report_project_observation(source, attempt, [], ["old/msg"])
        state = self.store.read(self.path)
        self.assertIn("old/msg", state["unresolved"][source])
        self.assertIn("old/msg", state["sources"][source]["identities"])
        self.assertEqual(len(state["sources"][source]["identities"]), 41)

    def test_project_identity_is_attributed_when_model_becomes_available(self):
        source, attempt, identity = "project:app", "ses_root", "child/msg"
        self.coordinator.report_project_observation(source, attempt, [], [identity])
        self.assertFalse(self._admission())
        self.coordinator.report_project_observation(
            source, attempt, [{"model": self.model, "terminal_id": identity}], [])
        state = self.store.read(self.path)
        self.assertEqual(state["sources"][source]["identities"][identity], list(self.model))
        self.assertNotIn(source, state["unresolved"])
        self.assertFalse(self._admission(), "model attribution creates a pending probe")

    def test_project_unresolved_attribution_is_attempt_scoped_and_current_probe_clears(self):
        source, attempt = "project:app", "ses_root"
        self.coordinator.report_project_observation(source, attempt, [], ["child/msg"])
        coord = QuotaCoordinator(self.path, self.lock, clock=lambda: self.now[0], session_id_factory=self.session_id,
                                 turn_id_factory=self.turn_id, legacy_model_resolver=lambda: self.model)
        self.assertEqual(coord.tick(self.adapter), "submitted")
        state = self.store.read(self.path)
        self.assertEqual(state["sources"][source]["identities"]["child/msg"], list(self.model))
        sub = self.adapter.submissions[-1]
        self.adapter.finish(sub, "succeeded", response_provider=self.model[0],
                            response_model=self.model[1],
                            response_variant=self.model[2], response_turn_id=sub[2])
        self.assertEqual(coord.tick(self.adapter), "cleared")
        self.assertTrue(self._admission())

    def test_repeated_unresolved_rereports_start_exactly_one_probe(self):
        resolver_coord = QuotaCoordinator(self.path, self.lock, clock=lambda: self.now[0], session_id_factory=self.session_id,
                                          turn_id_factory=self.turn_id, legacy_model_resolver=lambda: self.model)
        for _ in range(10):
            self.coordinator.report_unresolved("project:alpha", "ses_root", ["ses_root/msg_idle"])
            resolver_coord.tick(self.adapter)
            if self.adapter.submissions:
                sub = self.adapter.submissions[-1]
                if self.adapter.sessions[sub[1]][sub[2]]["state"] == "active":
                    self.adapter.finish(sub, "succeeded", response_provider=self.model[0],
                                        response_model=self.model[1],
                                        response_variant=self.model[2], response_turn_id=sub[2])
        self.assertEqual(len(self.adapter.submissions), 1, "the same evidence starts exactly one probe")
        self.assertFalse(resolver_coord.blocked())
        self.assertTrue(self._admission())
        state_before = self.store.read(self.path)
        self.assertFalse(self.coordinator.report_unresolved("project:alpha", "ses_root", ["ses_root/msg_idle"]))
        self.assertEqual(self.store.read(self.path), state_before, "a re-report changes no state")

    def test_release_unresolved_is_per_attempt_and_bounded_without_fifo(self):
        resolver_coord = QuotaCoordinator(self.path, self.lock, clock=lambda: self.now[0], session_id_factory=self.session_id,
                                          turn_id_factory=self.turn_id, legacy_model_resolver=lambda: self.model,
                                          release_model_resolver=lambda: None)
        source = "release-decision:alpha"
        self.coordinator.report_unresolved(source, "ses_attempt_0", ["ses_attempt_0"])
        for _ in range(10):
            self.coordinator.report_unresolved(source, "ses_attempt_0", ["ses_attempt_0"])
            resolver_coord.tick(self.adapter)
        # Repeated reports for one attempt start no re-probe and change no state; with no release
        # model proven, the paid resolver's model is never probed for this release identity.
        self.assertEqual(self.adapter.submissions, [])
        before = self.store.read(self.path)
        self.assertFalse(self.coordinator.report_unresolved(source, "ses_attempt_0", ["ses_attempt_0"]))
        self.assertEqual(self.store.read(self.path), before)
        # Many new attempts never grow the retained identities beyond the current attempt.
        for index in range(1, 501):
            self.coordinator.report_unresolved(source, f"ses_attempt_{index}", [f"ses_attempt_{index}"])
        state = self.store.read(self.path)
        self.assertEqual(list(state["sources"][source]["identities"]), ["ses_attempt_500"])
        self.assertEqual(state["unresolved"][source], ["ses_attempt_500"])
        self.assertNotIn("unresolved_seen", state)

    def test_drain_skips_probe_mutation(self):
        self.coordinator.report_failures("project:one", [{"model": self.model, "terminal_id": "idle-1"}])
        self.assertEqual(self.coordinator.tick(self.adapter, allow_mutation=lambda: False), "draining")
        self.assertEqual(self.adapter.submissions, [])

    def _incident_coordinator(self, required, *, now=None):
        """A coordinator whose configuration requires exactly ``required`` (None: resolver unavailable)."""
        return QuotaCoordinator(self.path, threading.Lock(), clock=lambda: self.now[0] if now is None else now,
                                session_id_factory=self.session_id, turn_id_factory=self.turn_id,
                                required_models_resolver=required)

    def test_incident_obsolete_block_is_retired_so_the_remaining_model_clears_the_gate(self):
        # #306 incident: Haiku (A) and Big Pickle (B) both blocked. The effective configuration now requires only A.
        obsolete = ("provider", "model-b", "default")
        self.coordinator.report_failures("project:alpha", [
            {"model": self.model, "terminal_id": "idle-a"},
            {"model": obsolete, "terminal_id": "idle-b"}])
        coord = self._incident_coordinator(lambda: {self.model})
        with self.assertLogs("autonomous-dev", "INFO") as logs:
            self.assertEqual(coord.tick(self.adapter), "submitted")
        self.assertEqual(logs.output, [
            "INFO:autonomous-dev:AI quota block retired for provider/model-b/default: required-models-excluded"])
        self.assertEqual([sub[0] for sub in self.adapter.submissions], [self.model], "obsolete B is never probed")
        sub_a = self.adapter.submissions[-1]
        self.adapter.finish(sub_a, "succeeded", response_provider=self.model[0],
                            response_model=self.model[1], response_variant=self.model[2],
                            response_turn_id=sub_a[2])
        self.assertEqual(coord.tick(self.adapter), "cleared")
        self.assertEqual(coord.models(), [])
        self.assertFalse(coord.blocked())
        self.assertTrue(self._admission())
        # The retirement keeps the failure history and never marks B as probe-tested.
        state = self.store.read(self.path)
        key_b = json.dumps(list(obsolete), separators=(",", ":"))
        self.assertEqual(state["models"][key_b]["cleared"], 0)
        self.assertEqual(state["models"][key_b]["retired"]["reason"], "required-models-excluded")
        self.assertEqual(state["sources"]["project:alpha"]["reports"][1]["terminal_id"], "idle-b")
        # A restart (new coordinator over the same database) keeps the gate open and never probes B.
        restarted = self._incident_coordinator(lambda: {self.model})
        self.assertFalse(restarted.blocked())
        self.assertEqual(restarted.tick(self.adapter), "clear")
        self.assertEqual([sub[0] for sub in self.adapter.submissions], [self.model])

    def test_incident_obsolete_model_in_flight_is_retired_and_the_probe_moves_to_the_required_model(self):
        obsolete = ("provider", "model-a", "default")
        required = ("provider", "model-z", "default")
        self.coordinator.report_failures("project:alpha", [
            {"model": obsolete, "terminal_id": "idle-old"},
            {"model": required, "terminal_id": "idle-req"}])
        # Before the configuration changed, the probe selected the obsolete model (no resolver yet).
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        self.assertEqual(self.adapter.submissions[-1][0], obsolete)
        coord = self._incident_coordinator(lambda: {required})
        self.assertEqual(coord.tick(self.adapter), "submitted")
        self.assertEqual(self.adapter.submissions[-1][0], required)
        sub = self.adapter.submissions[-1]
        self.adapter.finish(sub, "succeeded", response_provider=required[0], response_model=required[1],
                            response_variant=required[2], response_turn_id=sub[2])
        self.assertEqual(coord.tick(self.adapter), "cleared")
        self.assertTrue(self._admission())

    def test_required_pending_models_are_retained_and_still_probed_serially(self):
        other = ("provider", "model-b", "default")
        self.coordinator.report_failures("project:alpha", [{"model": self.model, "terminal_id": "idle-a"}])
        self.coordinator.report_failures("project:beta", [{"model": other, "terminal_id": "idle-b"}])
        coord = self._incident_coordinator(lambda: {self.model, other})
        self.assertEqual(coord.tick(self.adapter), "submitted")
        self.assertEqual(coord.models(), [self.model, other])
        self.assertFalse(self._admission())

    def test_resolver_none_raise_empty_or_malformed_retains_every_block(self):
        def raising():
            raise RuntimeError("configuration unreadable")
        self.coordinator.report_failures("project:alpha", [{"model": self.model, "terminal_id": "idle-a"}])
        for name, resolver in (("none", lambda: None), ("raise", raising), ("empty", lambda: set()),
                               ("not-a-set", lambda: ["provider", "model-a", "default"]),
                               ("malformed-member", lambda: {("only-one",)})):
            with self.subTest(resolver=name):
                coord = self._incident_coordinator(resolver)
                self.assertNotEqual(coord.tick(self.adapter), "clear")
                self.assertEqual(coord.models(), [self.model])
                self.assertTrue(coord.blocked())
                self.assertFalse(self._admission())
                state = self.store.read(self.path)
                self.assertNotIn("retired", state["models"][json.dumps(list(self.model), separators=(",", ":"))])

    def test_generation_bumped_during_the_resolver_call_is_not_retired(self):
        # New evidence for the same model arrives while the resolver runs outside the lock.
        def resolver():
            self.coordinator.report_failures("project:beta", [{"model": self.model, "terminal_id": "idle-late"}])
            return {("provider", "model-b", "default")}
        self.coordinator.report_failures("project:alpha", [{"model": self.model, "terminal_id": "idle-a"}])
        coord = self._incident_coordinator(resolver)
        coord.tick(self.adapter)
        state = self.store.read(self.path)
        key = json.dumps(list(self.model), separators=(",", ":"))
        self.assertNotIn("retired", state["models"][key], "the generation changed after the snapshot")
        self.assertEqual(coord.models(), [self.model])

    def test_late_result_of_a_turn_whose_model_was_retired_is_stale_and_clears_nothing(self):
        obsolete = ("provider", "model-b", "default")
        self.coordinator.report_failures("project:alpha", [{"model": obsolete, "terminal_id": "idle-b"}])
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        old_session, old_turn = self.adapter.submissions[-1][1], self.adapter.submissions[-1][2]
        coord = self._incident_coordinator(lambda: {self.model})

        class RetireWhileObserving(Adapter):
            """The obsolete turn reports success only after the retiring coordinator has moved the probe away."""
            def reconcile(inner, model, session_id, turn_id):
                if (session_id, turn_id) == (old_session, old_turn):
                    coord.tick(self.adapter)
                    return {"state": "terminal", "outcome": "succeeded", "response_provider": obsolete[0],
                            "response_model": obsolete[1], "response_variant": obsolete[2],
                            "response_turn_id": turn_id}
                return {"state": "absent"}

        self.assertEqual(self.coordinator.tick(RetireWhileObserving()), "stale")
        self.assertEqual(coord.models(), [])
        self.assertFalse(coord.blocked())
        # The retired model still blocks again on genuinely new evidence; the stale result cleared nothing.
        self.assertTrue(coord.report_failures("project:alpha", [{"model": obsolete, "terminal_id": "idle-new"}]))
        self.assertTrue(coord.blocked())

    def test_legacy_and_unresolved_blocks_are_never_retired(self):
        # Neither block names a model, so a retirement of the model beside it must not happen: the probe still runs.
        required = lambda: {("provider", "model-z", "default")}
        key_a = json.dumps(list(self.model), separators=(",", ":"))
        for name in ("legacy", "unresolved"):
            with self.subTest(block=name):
                path = Path(self.tmp.name) / f"{name}.db"
                storage.create_database(path, origin="fresh")
                coord = QuotaCoordinator(path, threading.Lock(), clock=lambda: self.now[0],
                                         session_id_factory=self.session_id, turn_id_factory=self.turn_id,
                                         required_models_resolver=required)
                if name == "legacy":
                    self.store.write(path, {"until": 1, "recorded_at": 10, "failures": 2})
                else:
                    coord.report_unresolved("project:beta", "ses_1", ["ses_1"])
                coord.report_failures("project:alpha", [{"model": self.model, "terminal_id": "idle-a"}])
                self.assertEqual(coord.tick(self.adapter), "submitted")
                self.assertEqual(self.adapter.submissions[-1][0], self.model)
                state = self.store.read(path)
                self.assertNotIn("retired", state["models"][key_a])
                self.assertTrue(state.get("legacy_blocked") or state.get("unresolved"))
                self.assertTrue(coord.blocked())

    def test_obsolete_probe_in_retry_wait_is_retired_and_the_required_model_is_probed_at_once(self):
        # The #306 incident shape: the obsolete model is the probe and sits in a quota retry wait.
        obsolete = ("provider", "model-b", "default")
        self.coordinator.report_failures("project:alpha", [{"model": obsolete, "terminal_id": "idle-b"}])
        self.coordinator.report_failures("project:beta", [{"model": self.model, "terminal_id": "idle-a"}])
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        old = self.adapter.submissions[-1]
        self.assertEqual(old[0], obsolete)
        self.adapter.finish(old, "quota")
        self.assertEqual(self.coordinator.tick(self.adapter), "quota-wait")
        # Same clock, still inside the 60 s wait: the retirement alone moves the probe to the required model now.
        coord = self._incident_coordinator(lambda: {self.model})
        self.assertEqual(coord.tick(self.adapter), "submitted")
        new = self.adapter.submissions[-1]
        self.assertEqual(new[0], self.model)
        self.assertNotEqual(new[1:], old[1:], "the next attempt has fresh session and turn identities")
        probe = self.store.read(self.path)["probe"]
        self.assertEqual((probe["failures"], probe["due_at"]), (0, 0))

    def test_replay_of_retired_evidence_is_retired_again_only_after_its_fingerprint_leaves_the_window(self):
        # Two entry points carry the same evidence:
        # - report_failures: the source slot keeps the last 32 fingerprints in ``seen``. While the old fingerprint
        #   is in that window, an exact replay is ignored. After 32 later distinct snapshots of the slot evict it,
        #   the same evidence counts as new again, bumps the model, and the next tick retires it again.
        # - report_project_observation: the same attempt keeps its identities, so re-reading them never bumps.
        # A genuinely new terminal identity always blocks again.
        required = ("provider", "model-z", "default")
        old_reports = [{"model": self.model, "terminal_id": "idle-old"}]
        observed = [{"model": self.model, "terminal_id": "ses_root/m1"}]
        self.coordinator.report_failures("project:alpha", old_reports)
        self.coordinator.report_project_observation("project:obs", "ses_root", observed, [])
        coord = self._incident_coordinator(lambda: {required})
        self.assertEqual(coord.tick(self.adapter), "clear")
        self.assertEqual(coord.models(), [])
        self.assertFalse(coord.report_failures("project:alpha", old_reports))
        self.assertFalse(coord.report_project_observation("project:obs", "ses_root", observed, []))
        self.assertFalse(coord.blocked())
        for index in range(32):
            coord.report_failures("project:alpha", [{"model": required, "terminal_id": f"idle-z{index}"}])
        self.assertTrue(coord.report_failures("project:alpha", old_reports))
        self.assertTrue(coord.blocked())
        self.assertEqual(coord.tick(self.adapter), "submitted")
        self.assertEqual(self.adapter.submissions[-1][0], required)
        self.assertEqual(coord.models(), [required])
        record = self.store.read(self.path)["models"][json.dumps(list(self.model), separators=(",", ":"))]
        self.assertEqual(record["retired"]["generation"], record["generation"])
        self.assertTrue(coord.report_failures("project:alpha", [{"model": self.model, "terminal_id": "idle-new"}]))
        self.assertIn(self.model, coord.models())

    def _admission(self):
        with paid_admission(self.path) as allowed:
            return allowed


class RetryBackoffTests(unittest.TestCase):
    """Issue #152 slice A: capped consecutive-failure backoff and fresh identities per attempt."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "state" / storage.DB_NAME
        self.path.parent.mkdir(parents=True)
        storage.create_database(self.path, origin="fresh")
        self.store = Store(self.path)
        self.lock = threading.Lock()
        self.now = [1000.0]
        self.ids = iter(range(1, 1000))

        def session_id():
            return "ses_" + str(next(self.ids))

        def turn_id():
            return "msg_" + str(next(self.ids))

        self.session_id = session_id
        self.turn_id = turn_id
        self.coordinator = QuotaCoordinator(
            self.path, self.lock, clock=lambda: self.now[0], session_id_factory=session_id,
            turn_id_factory=turn_id)
        self.adapter = Adapter()
        self.model = ("provider", "model-a", "default")

    def _start(self):
        self.coordinator.report_failures("project:one", [{"model": self.model, "terminal_id": "idle-1"}])
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        return self.adapter.submissions[-1]

    def _probe(self):
        return self.store.read(self.path)["probe"]

    def _wait_out(self, delay):
        self.now[0] += delay
        self.assertEqual(self.coordinator.tick(self.adapter), "retry-ready")
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        return self.adapter.submissions[-1]

    def test_consecutive_failures_follow_the_capped_backoff_sequence_with_mixed_outcomes(self):
        # quota, other (provider.auth), interrupted, quota, other, quota: 60,120,240,480,600,600.
        outcomes = ["quota", "other", "interrupted", "quota", "other", "quota"]
        expected = [60.0, 120.0, 240.0, 480.0, 600.0, 600.0]
        submission = self._start()
        sessions, turns = [submission[1]], [submission[2]]
        for position, (outcome, delay) in enumerate(zip(outcomes, expected, strict=True), start=1):
            self.adapter.finish(submission, outcome)
            wait = "quota-wait" if outcome == "quota" else "technical-wait"
            self.assertEqual(self.coordinator.tick(self.adapter), wait)
            self.assertEqual(self._probe()["failures"], position)
            self.assertEqual(self._probe()["due_at"] - self.now[0], delay)
            # Repeated ticks inside the wait neither count nor move due_at.
            self.assertIn(self.coordinator.tick(self.adapter), {"retry-wait", "technical-wait"})
            self.assertEqual(self._probe()["due_at"] - self.now[0], delay)
            submission = self._wait_out(delay)
            sessions.append(submission[1])
            turns.append(submission[2])
        self.assertEqual(len(set(sessions)), len(outcomes) + 1, "every attempt has its own session")
        self.assertEqual(len(set(turns)), len(outcomes) + 1, "every attempt has its own turn")

    def test_no_second_submit_while_the_turn_is_active_or_uncertain(self):
        submission = self._start()
        self.assertEqual(self.coordinator.tick(self.adapter), "active")
        self.adapter.sessions[submission[1]][submission[2]] = {"state": "uncertain"}
        for _ in range(3):
            self.assertEqual(self.coordinator.tick(self.adapter), "uncertain")
        # Time passing does not make an uncertain turn safe to resend: the same identities stay, no new submit.
        self.now[0] += 10 ** 6
        self.assertEqual(self.coordinator.tick(self.adapter), "uncertain")
        self.assertEqual(self.adapter.submissions, [submission])

    def test_restart_mid_wait_keeps_failures_due_at_and_identities(self):
        submission = self._start()
        self.adapter.finish(submission, "quota")
        self.assertEqual(self.coordinator.tick(self.adapter), "quota-wait")
        before = self._probe()
        restarted = QuotaCoordinator(self.path, threading.Lock(), clock=lambda: self.now[0],
                                     session_id_factory=self.session_id, turn_id_factory=self.turn_id)
        self.assertEqual(restarted.tick(self.adapter), "retry-wait")
        after = self._probe()
        for key in ("failures", "due_at", "session_id", "turn_id", "phase"):
            self.assertEqual(after[key], before[key], key)
        self.assertEqual(after["failures"], 1)

    def test_restart_after_submit_intent_does_not_resubmit_an_active_turn(self):
        submission = self._start()
        restarted = QuotaCoordinator(self.path, threading.Lock(), clock=lambda: self.now[0],
                                     session_id_factory=self.session_id, turn_id_factory=self.turn_id)
        self.assertEqual(restarted.tick(self.adapter), "active")
        self.assertEqual(self.adapter.submissions, [submission])

    def test_restart_after_submit_intent_does_not_resubmit_an_uncertain_turn(self):
        submission = self._start()
        self.adapter.sessions[submission[1]][submission[2]] = {"state": "uncertain"}
        restarted = QuotaCoordinator(self.path, threading.Lock(), clock=lambda: self.now[0],
                                     session_id_factory=self.session_id, turn_id_factory=self.turn_id)
        for _ in range(2):
            self.assertEqual(restarted.tick(self.adapter), "uncertain")
        self.now[0] += 10 ** 6
        self.assertEqual(restarted.tick(self.adapter), "uncertain")
        self.assertEqual(self.adapter.submissions, [submission])
        self.assertEqual(self._probe()["session_id"], submission[1])
        self.assertEqual(self._probe()["turn_id"], submission[2])

    def test_wait_phase_loss_keeps_the_original_due_time_and_resumes_the_sequence(self):
        # A confirmed quota failure (60 s), then its session is deleted during the wait. The rotation must not
        # bypass the backoff: no submit before the original due_at, exactly one submit with fresh ids after it,
        # and the next failure continues the sequence at 120 s.
        submission = self._start()
        self.adapter.finish(submission, "quota")
        self.assertEqual(self.coordinator.tick(self.adapter), "quota-wait")
        original_due = self._probe()["due_at"]
        self.assertEqual(original_due - self.now[0], 60.0)
        self.adapter.sessions[submission[1]] = {submission[2]: {"state": "missing"}}
        self.assertEqual(self.coordinator.tick(self.adapter), "recreated")
        self.assertEqual(self._probe()["failures"], 1)
        self.assertEqual(self._probe()["due_at"], original_due)
        self.assertNotEqual((self._probe()["session_id"], self._probe()["turn_id"]),
                            (submission[1], submission[2]))
        self.assertEqual(len(self.adapter.submissions), 1)
        self.now[0] += 59.0
        self.assertEqual(self.coordinator.tick(self.adapter), "retry-wait")
        self.assertEqual(len(self.adapter.submissions), 1)
        self.now[0] += 1.0
        # The loss left the probe in observe with the original due_at: the first tick at or after it submits once.
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        self.assertEqual(len(self.adapter.submissions), 2)
        resumed = self.adapter.submissions[-1]
        self.assertNotEqual(resumed[1], submission[1])
        self.assertNotEqual(resumed[2], submission[2])
        self.adapter.finish(resumed, "quota")
        self.assertEqual(self.coordinator.tick(self.adapter), "quota-wait")
        self.assertEqual(self._probe()["failures"], 2)
        self.assertEqual(self._probe()["due_at"] - self.now[0], 120.0)

    def test_pending_submit_loss_without_a_confirmed_failure_stays_immediately_retryable(self):
        # A real loss of a pending-submit turn (no confirmed failure yet) keeps today's immediate retry.
        submission = self._start()
        self.adapter.sessions[submission[1]] = {submission[2]: {"state": "missing"}}
        self.assertEqual(self.coordinator.tick(self.adapter), "recreated")
        self.assertEqual(self._probe()["due_at"], 0.0)
        self.assertEqual(self._probe()["failures"], 0)
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        self.assertEqual(len(self.adapter.submissions), 2)
        self.assertNotEqual(self.adapter.submissions[-1][1], submission[1])
        self.assertNotEqual(self.adapter.submissions[-1][2], submission[2])

    def test_idle_rotation_uses_a_new_session_after_the_previous_success(self):
        submission = self._start()
        self.adapter.finish(submission, "succeeded", response_provider=self.model[0],
                            response_model=self.model[1], response_variant=self.model[2],
                            response_turn_id=submission[2])
        self.assertEqual(self.coordinator.tick(self.adapter), "cleared")
        self.assertEqual(self._probe()["phase"], "idle")
        idle_session = self._probe()["session_id"]
        self.assertNotEqual(idle_session, submission[1])
        self.assertNotEqual(self._probe()["turn_id"], submission[2])
        # A new report leaves idle: the new attempt uses a session different from the successful one.
        self.coordinator.report_failures("project:one", [{"model": self.model, "terminal_id": "idle-2"}])
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        after_idle = self.adapter.submissions[-1]
        self.assertNotEqual(after_idle[1], submission[1])
        self.assertNotEqual(after_idle[1], idle_session)
        self.assertNotEqual(after_idle[2], submission[2])

    def test_verified_success_resets_the_backoff_to_the_first_delay(self):
        submission = self._start()
        self.adapter.finish(submission, "quota")
        self.coordinator.tick(self.adapter)
        self.coordinator.tick(self.adapter)
        self.assertEqual(self._probe()["failures"], 1)
        submission = self._wait_out(60.0)
        self.adapter.finish(submission, "quota")
        self.assertEqual(self.coordinator.tick(self.adapter), "quota-wait")
        self.assertEqual(self._probe()["failures"], 2)
        self.assertEqual(self._probe()["due_at"] - self.now[0], 120.0)
        submission = self._wait_out(120.0)
        self.adapter.finish(submission, "succeeded", response_provider=self.model[0],
                            response_model=self.model[1], response_variant=self.model[2],
                            response_turn_id=submission[2])
        self.assertEqual(self.coordinator.tick(self.adapter), "cleared")
        self.assertEqual(self._probe()["failures"], 0)
        self.assertEqual(self._probe()["phase"], "idle")
        # The next failure after the success starts again at the first delay.
        self.coordinator.report_failures("project:one", [{"model": self.model, "terminal_id": "idle-2"}])
        submission = self._start_after_idle()
        self.adapter.finish(submission, "quota")
        self.coordinator.tick(self.adapter)
        self.assertEqual(self._probe()["failures"], 1)
        self.assertEqual(self._probe()["due_at"] - self.now[0], 60.0)

    def _start_after_idle(self):
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        return self.adapter.submissions[-1]

    def test_generation_bump_during_wait_does_not_reset_or_shorten_the_schedule(self):
        submission = self._start()
        self.adapter.finish(submission, "quota")
        self.coordinator.tick(self.adapter)
        before = self._probe()
        self.coordinator.report_failures("project:two", [{"model": self.model, "terminal_id": "idle-9"}])
        after = self._probe()
        self.assertEqual(after["failures"], before["failures"])
        self.assertEqual(after["due_at"], before["due_at"])
        self.assertEqual(after["session_id"], before["session_id"])
        self.assertEqual(self.coordinator.tick(self.adapter), "retry-wait")

    def test_two_pending_models_are_serialized_with_clean_sessions(self):
        other = ("provider", "model-b", "default")
        self.coordinator.report_failures("project:one", [
            {"model": self.model, "terminal_id": "idle-1"},
            {"model": other, "terminal_id": "idle-2"},
        ])
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        first = self.adapter.submissions[-1]
        self.adapter.finish(first, "succeeded", response_provider=self.model[0],
                            response_model=self.model[1], response_variant=self.model[2],
                            response_turn_id=first[2])
        self.assertEqual(self.coordinator.tick(self.adapter), "cleared")
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        second = self.adapter.submissions[-1]
        self.assertEqual(second[0], other)
        self.assertNotEqual(second[1], first[1])
        self.assertNotEqual(second[2], first[2])
        self.assertEqual(len(self.adapter.submissions), 2)

    def test_several_projects_reporting_the_same_model_submit_once(self):
        self.coordinator.report_failures("project:one", [{"model": self.model, "terminal_id": "idle-1"}])
        self.coordinator.report_failures("project:two", [{"model": self.model, "terminal_id": "idle-2"}])
        self.coordinator.report_failures("project:three", [{"model": self.model, "terminal_id": "idle-3"}])
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        self.assertEqual(self.coordinator.tick(self.adapter), "active")
        self.assertEqual(len(self.adapter.submissions), 1)

    def test_submission_due_truth_table(self):
        self.assertFalse(self.coordinator.submission_due())  # no pending model
        self.coordinator.report_failures("project:one", [{"model": self.model, "terminal_id": "idle-1"}])
        self.assertTrue(self.coordinator.submission_due())  # pending, probe absent
        submission = self._start()  # now pending-submit with a persisted submit intent
        self.assertFalse(self.coordinator.submission_due())  # active turn: intent set, not due
        self.adapter.finish(submission, "quota")
        self.coordinator.tick(self.adapter)
        self.assertFalse(self.coordinator.submission_due())  # retry-wait, due in the future
        self.now[0] += 60
        self.assertTrue(self.coordinator.submission_due())  # retry-wait with due_at <= clock
        self.assertEqual(self.coordinator.tick(self.adapter), "retry-ready")
        self.assertTrue(self.coordinator.submission_due())  # idle-equivalent observe with no intent
        self.assertEqual(self.coordinator.tick(self.adapter), "submitted")
        self.assertFalse(self.coordinator.submission_due())  # intent now persisted
        self.adapter.finish(self.adapter.submissions[-1], "succeeded", response_provider=self.model[0],
                            response_model=self.model[1], response_variant=self.model[2],
                            response_turn_id=self.adapter.submissions[-1][2])
        self.assertEqual(self.coordinator.tick(self.adapter), "cleared")
        self.assertFalse(self.coordinator.submission_due())  # clear gate: nothing pending

    def test_submission_due_is_false_for_unresolved_or_legacy_without_a_pending_model(self):
        self.coordinator.report_unresolved("project:one", "att-1", ["ses_unknown"])
        self.assertFalse(self.coordinator.submission_due())
        self.assertEqual(self.coordinator.tick(self.adapter), "blocked")

    def test_project_failures_reports_identities_only_for_the_current_attempt(self):
        self.assertEqual(self.coordinator.project_failures("project:one", "att-1"), frozenset())
        self.coordinator.report_project_observation("project:one", "att-1",
                                                    [{"model": self.model, "terminal_id": "t1"}],
                                                    ["t-unknown"], malformed=["t-bad"])
        self.assertEqual(self.coordinator.project_failures("project:one", "att-1"),
                         frozenset({"t1", "t-unknown", "t-bad"}))
        self.assertEqual(self.coordinator.project_failures("project:one", "att-2"), frozenset())
        self.assertEqual(self.coordinator.project_failures("project:two", "att-1"), frozenset())

    def test_failures_validation_rejects_negative_bool_and_non_int(self):
        self._start()  # a probe row exists to carry the failures field
        for bad in (-1, True, "1", 1.5):
            state = self.store.read(self.path)
            state["probe"] = {**state["probe"], "failures": bad}
            with self.assertRaises(ValueError):
                ai_quota.validate_state(state, legacy_ok=False)


if __name__ == "__main__":
    unittest.main()
