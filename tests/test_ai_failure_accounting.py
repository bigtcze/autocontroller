"""Issue #152 slice B item 4: project accounting of AI execution failures, through the real run_wrapper.

Offline: temporary state with the real controller.db, the real quota coordinator and a real (empty) git checkout.
Only the wrapper process is fake: Popen returns a finished process with a chosen rc, and the wrapper's
--observe-pending answer is a chosen JSON document. The probe adapter is a Python object standing in for OpenCode.
No sleeps: the coordinator clock is fixed.

Rules under test: the first failure of a root costs nothing (gate closed, no retry, no count, marker and root kept);
after the availability check succeeds, a repeat of the same root's failure in a newly admitted run is one retry and one
project failure; a gate closed by another project costs nothing; an unverifiable observation costs nothing.
"""
import json
import subprocess
import threading
import unittest
from unittest.mock import patch

import isolation  # noqa: E402, F401  (test isolation, issue #303)
from test_project_recovery import RecoveryBase, m, NOW, NAME
import controller_db as cdb
import controller_base  # noqa: E402
import controller_github  # noqa: E402
import controller_worker  # noqa: E402

ROOT_ID = "ses_root"
MODEL_TUPLE = ("acme", "model-x", "default")


class ProbeAdapter:
    """Stands in for OpenCode. ``succeed_last`` answers the probe's last submission with a verified success."""

    def __init__(self):
        self.submissions = []
        self.sessions = {}

    def ensure_session(self, model, session_id):
        self.sessions.setdefault(session_id, {})

    def reconcile(self, model, session_id, turn_id):
        return self.sessions.get(session_id, {}).get(turn_id, {"state": "absent"})

    def preflight(self, model, session_id, turn_id):
        return None

    def submit(self, model, session_id, turn_id):
        self.submissions.append((model, session_id, turn_id))
        self.sessions.setdefault(session_id, {})[turn_id] = {"state": "active"}

    def succeed_last(self):
        model, session_id, turn_id = self.submissions[-1]
        self.sessions[session_id][turn_id] = {
            "state": "terminal", "outcome": "succeeded", "response_provider": model[0],
            "response_model": model[1], "response_variant": model[2], "response_turn_id": turn_id}


class FinishedProc:
    """A wrapper process that already exited with ``rc``; Popen never starts a real group."""

    def __init__(self, rc):
        self.pid = 4242
        self._rc = rc

    def poll(self):
        return self._rc

    def wait(self, timeout=None):
        return self._rc


def observed(state, error_types, *, turns=None):
    """The wrapper's --observe-pending document for the root ROOT_ID.

    The wrapper's attempt id is the root's session id (opencode-project-safe.py: ``attempt_id = root_id``), so every run
    of the same root reports the same attempt; a repeat is a new turn id under it. ``turns`` names the turn of each row.
    The wrapper names the default variant explicitly ("default"); a present null variant is malformed, not default.
    """
    names = turns or [f"msg_{i}" for i in range(len(error_types))]
    rows = [{"session_id": ROOT_ID, "turn_id": name, "error_type": error_type, "provider_id": MODEL_TUPLE[0],
             "model_id": MODEL_TUPLE[1], "variant": MODEL_TUPLE[2]}
            for name, error_type in zip(names, error_types, strict=True)]
    return json.dumps({"state": state, "evidence": rows, "text": "",
                       "attempt_id": ROOT_ID if rows else None,
                       "unresolved_identities": [], "malformed_identities": []})


class AccountingBase(RecoveryBase):
    """A real worker: marker, checkpoint and recovery record in controller.db; a real checkout; a real coordinator."""

    def setUp(self):
        super().setUp()
        # A checkout with one commit: recovery evidence reads HEAD and the porcelain status, and an unborn HEAD is
        # unreadable (fail closed, counts nothing). The commit is local, offline and in the temporary directory.
        git = ["git", "-C", str(self.checkout), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run(["git", "init", "-q", str(self.checkout)], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "base"], check=True)
        self.worker.state.directory = self.checkout
        self.probe = ProbeAdapter()
        # The worker's own coordinator (same database); the probe stands in for OpenCode and the model is fixed.
        self.quota = self.worker.state.quota
        self.quota.release_model_resolver = lambda: MODEL_TUPLE
        self.quota.legacy_model_resolver = lambda: None
        self.quota.session_id_factory = self._fresh("ses_fresh")
        self.quota.turn_id_factory = self._fresh("msg_fresh")
        self.quota.clock = lambda: NOW
        self.seed_root()

    @staticmethod
    def _fresh(prefix):
        counter = iter(range(1, 100_000))
        return lambda: f"{prefix}_{next(counter)}"

    def seed_root(self, resume_attempts=0):
        """An admitted recovery root (ROOT_ID) with its marker, and the issue checkpoint, both kept in controller.db."""
        cdb.seed_marker(self.state, NAME, {"title": "alpha issue #7 rw", "status": "running", "session_id": ROOT_ID,
                                           "pid": None, "boot_id": None, "opencode": "v2", "started": NOW - 100,
                                           "resume_attempts": resume_attempts})

    def fake_wrapper_observation(self, observation_text):
        """Answer the wrapper's --observe-pending with ``observation_text``; git reads stay real."""
        real_command = controller_github.command

        def fake_command(argv, **kwargs):
            if len(argv) > 1 and argv[1] == str(self.worker.state.wrapper) and argv[-1] == "--observe-pending":
                return observation_text
            return real_command(argv, **kwargs)

        return patch.object(controller_github, "command", side_effect=fake_command)

    def run_pass(self, rc, observation_text, *, phase="code"):
        """One real run_wrapper pass: the fake wrapper exits with ``rc`` and answers --observe-pending with the text.

        The fake wrapper admits one same-root recovery turn while it runs, after run_wrapper has read its attempt count:
        the marker's resume_attempts goes up by one, as the real wrapper does. Returns run_wrapper's rc and fresh-root.
        """
        real_command = controller_github.command
        real_popen = m.subprocess.Popen

        def admit_turn():
            marker = self.worker.state.marker()
            if marker is not None:
                cdb.seed_marker(self.state, NAME, {**marker, "resume_attempts": int(marker.get("resume_attempts", 0)) + 1,
                                                   "last_resume": NOW - 50})

        def fake_command(argv, **kwargs):
            # Only the wrapper is fake; git reads (checkout HEAD, status) run for real on the empty checkout.
            if len(argv) > 1 and argv[1] == str(self.worker.state.wrapper):
                if argv[-1] == "--observe-pending":
                    return observation_text
                raise AssertionError(f"unexpected wrapper call {argv[-1:]}")
            return real_command(argv, **kwargs)

        def fake_popen(argv, *args, **kwargs):
            # Only the wrapper's run is a finished fake process; any other spawn keeps the real Popen.
            if len(argv) > 1 and argv[1] == str(self.worker.state.wrapper):
                admit_turn()
                return FinishedProc(rc)
            return real_popen(argv, *args, **kwargs)

        with patch.object(m.subprocess, "Popen", side_effect=fake_popen), \
             patch.object(controller_github, "command", side_effect=fake_command), \
             patch.object(self.worker.execution, "memory_gate"), patch.object(self.worker.state, "env", return_value={}), \
             patch.object(self.worker.execution, "drain_group"), patch.object(self.worker.stall, "stall_check", return_value=None), \
             patch.object(self.worker.budget, "request_fresh_root") as fresh:
            rc_out, _ = self.worker.execution.run_wrapper("PROMPT", "issue", 7, phase=phase)
        return rc_out, fresh

    def verify_model(self):
        """The availability check: a submitted probe is verified successful, so the gate opens for this model."""
        self.assertEqual(self.quota.tick(self.probe, allow_mutation=lambda: True), "submitted")
        self.probe.succeed_last()
        self.assertEqual(self.quota.tick(self.probe, allow_mutation=lambda: True), "cleared")
        self.assertFalse(self.quota.blocked(), "a verified probe clears the gate")

    def recovery_count(self):
        return int((self.worker.budget.recovery_record() or {}).get("count", 0))

    def root_and_checkpoint_kept(self):
        self.assertTrue(self.worker.state.has_marker(), "the marker is kept")
        self.assertEqual((self.worker.state.marker() or {}).get("session_id"), ROOT_ID, "the root is kept")
        self.assertTrue(cdb.read_checkpoint(self.worker), "the checkpoint is kept")


class FirstFailureCostsNothing(AccountingBase):
    """Item 4a: a first generic failure of a root closes the gate for its own verification and costs nothing."""

    def test_first_generic_failure_closes_the_gate_without_retry_count_or_marker_loss(self):
        rc, fresh = self.run_pass(1, observed("stopped", ["provider.auth"]))
        self.assertEqual(rc, 1)
        self.assertTrue(self.quota.blocked(), "the failure closes the availability gate")
        self.assertIsNone(self.retries().get("issue:7"), "the first failure records no retry")
        self.assertEqual(self.recovery_count(), 0, "the first failure is not counted")
        self.root_and_checkpoint_kept()
        self.assertFalse(self.worker.execution.repeated_ai_failure, "the first failure is not a repeat")
        fresh.assert_not_called()
        with self.fake_wrapper_observation(observed("stopped", ["provider.auth"], turns=["msg_a"])):
            self.assertTrue(self.worker.execution.wrapper_failed(), "the caller defers to the owned, unverified root")
        self.assertFalse(self.worker.execution.repeated_ai_failure)


class RepeatAfterVerificationIsOneRetry(AccountingBase):
    """Items 4b and 4c: after the availability check, the same root's new failure is one retry and one count."""

    def test_same_root_failure_after_verification_records_one_retry_and_one_count(self):
        self.run_pass(1, observed("stopped", ["provider.auth"], turns=["msg_a"]))
        self.verify_model()
        self.seed_root(resume_attempts=0)  # the verified root is resumed: the wrapper admits a new same-root turn
        rc, fresh = self.run_pass(1, observed("stopped", ["provider.auth"], turns=["msg_b"]))
        self.assertEqual(rc, 1)
        self.assertTrue(self.worker.execution.repeated_ai_failure, "a repeated failure of the same root is a project failure")
        self.assertEqual(self.recovery_count(), 1, "one counted recovery attempt")
        self.root_and_checkpoint_kept()
        self.assertTrue(self.quota.blocked(), "the gate is closed again for the new failure")
        fresh.assert_not_called()


class ForeignGateAndBrokenObservation(AccountingBase):
    """Items 4d and 4e: a gate closed by another project costs nothing; an unverifiable observation costs nothing."""

    def test_gate_closed_by_another_project_with_no_own_evidence_counts_nothing(self):
        # Another project's failure closes the shared gate; this project's run ends rc != 0 with no own evidence.
        self.quota.report_failures("project:beta", [{"model": MODEL_TUPLE, "terminal_id": "beta-ses/msg-1"}])
        self.assertTrue(self.quota.blocked())
        self.run_pass(1, observed("stopped", []))
        self.assertEqual(self.recovery_count(), 0, "another project's gate costs this project nothing")
        self.assertFalse(self.worker.execution.repeated_ai_failure)
        self.root_and_checkpoint_kept()

    def test_observe_pending_failure_counts_nothing_and_keeps_the_flag_false(self):
        self.run_pass(1, observed("stopped", ["provider.auth"], turns=["msg_a"]))
        self.verify_model()
        self.seed_root(resume_attempts=0)
        with patch.object(self.worker.execution, "observe_pending", side_effect=m.ControllerError("unreadable observation")):
            rc, _ = self.run_pass(1, observed("stopped", ["provider.auth"], turns=["msg_b"]))
        self.assertEqual(rc, 1)
        self.assertFalse(self.worker.execution.repeated_ai_failure, "an unverified observation never sets the repeat flag")
        self.assertEqual(self.recovery_count(), 0, "an unverified observation counts nothing")
        self.root_and_checkpoint_kept()


class RepeatOfQuotaTypeIsOneRetry(AccountingBase):
    """Item 4g: a repeated quota-type failure of the same root is accounted exactly like a generic repeat."""

    def test_quota_type_repeat_after_verification_is_one_retry_and_one_count(self):
        self.run_pass(1, observed("stopped", ["provider.rate-limit"], turns=["msg_a"]))
        self.verify_model()
        self.seed_root(resume_attempts=0)
        rc, fresh = self.run_pass(1, observed("stopped", ["provider.rate-limit"], turns=["msg_b"]))
        self.assertEqual(rc, 1)
        self.assertTrue(self.worker.execution.repeated_ai_failure)
        self.assertEqual(self.recovery_count(), 1)
        self.root_and_checkpoint_kept()
        fresh.assert_not_called()


class SingleProbeAcrossConcurrentProjects(AccountingBase):
    """Item 2: two projects report failures concurrently on one database: one probe at a time, a third project refused.

    Two real workers (alpha reports provider.auth, beta provider.rate-limit) report through the real observation path
    in two threads; the fake wrapper answers each by its checkout directory. A third real worker (gamma) is refused by
    its real run_wrapper with 75 before anything starts. Nothing is running in this test, so no signal is possible here;
    the running-process test (RunningProcessIsNotSignalled) covers that.
    """

    def test_two_projects_one_probe_and_third_project_refused(self):
        beta_dir = self.base / "beta"
        beta_dir.mkdir()
        beta_worker = controller_worker.ProjectWorker({"name": "beta", "repo": "example-owner/beta", "directory": str(beta_dir),
                                       "project_owner": "example-owner", "project_number": 2},
                                      {"state_dir": str(self.state), "poll_seconds": 300,
                                       "wrapper": "/tmp/guard", "opencode": "/tmp/opencode"},
                                      threading.Event(), threading.Lock())
        self.addCleanup(beta_worker.close)
        gamma_dir = self.base / "gamma"
        gamma_dir.mkdir()
        gamma_worker = controller_worker.ProjectWorker({"name": "gamma", "repo": "example-owner/gamma", "directory": str(gamma_dir),
                                        "project_owner": "example-owner", "project_number": 3},
                                       {"state_dir": str(self.state), "poll_seconds": 300,
                                        "wrapper": "/tmp/guard", "opencode": "/tmp/opencode"},
                                       threading.Event(), threading.Lock())
        self.addCleanup(gamma_worker.close)
        for worker in (self.worker, beta_worker, gamma_worker):
            worker.state.quota.release_model_resolver = lambda: MODEL_TUPLE
            worker.state.quota.legacy_model_resolver = lambda: MODEL_TUPLE

        answers = {
            str(self.checkout): observed("stopped", ["provider.auth"], turns=["msg_alpha"]),
            str(beta_dir): observed("stopped", ["provider.rate-limit"], turns=["msg_beta"]),
        }
        real_command = controller_github.command

        def fake_command(argv, **kwargs):
            if len(argv) > 1 and argv[1] == str(self.worker.state.wrapper) and argv[-1] == "--observe-pending":
                return answers[str(kwargs["cwd"])]
            return real_command(argv, **kwargs)

        errors = []
        barrier = threading.Barrier(2)

        def observe(worker):
            try:
                barrier.wait(timeout=10)
                worker.execution.observe_pending()
            except Exception as exc:  # reported below, never swallowed
                errors.append(exc)

        with patch.object(controller_github, "command", side_effect=fake_command):
            threads = [threading.Thread(target=observe, args=(self.worker,)),
                       threading.Thread(target=observe, args=(beta_worker,))]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
        self.assertEqual(errors, [], "concurrent observations are not errors")
        self.assertTrue(self.worker.state.quota.blocked(), "both failures closed the shared gate")

        submits = []

        class CountingAdapter(ProbeAdapter):
            def submit(self, model, session_id, turn_id):
                submits.append((session_id, turn_id))
                super().submit(model, session_id, turn_id)

        adapter = CountingAdapter()
        first = self.worker.state.quota.tick(adapter, allow_mutation=lambda: True)
        second = beta_worker.state.quota.tick(adapter, allow_mutation=lambda: True)
        self.assertEqual(first, "submitted")
        self.assertNotEqual(second, "submitted", "a second project does not start a second probe")
        self.assertEqual(len(submits), 1, "exactly one probe submission in total")

        # A third real project's new paid work is refused before anything starts: run_wrapper returns 75, no spawn.
        spawned = []
        with patch.object(m.subprocess, "Popen", side_effect=lambda *a, **k: spawned.append(a)):
            third_rc, _ = gamma_worker.execution.run_wrapper("PROMPT", "issue", 7)
        self.assertEqual(third_rc, 75, "new work in a further project is refused with the pause code")
        self.assertEqual(spawned, [], "no wrapper process is started for refused work")


class RunningProcessIsNotSignalled(AccountingBase):
    """Item 8, observed: a process already running when another project closes the gate is not signalled.

    The real run_wrapper runs for alpha in a thread. Its wrapper process is a fake whose poll() returns None (still
    running) until the test releases it. The process's first poll sets ``loop_started``; another project's real
    observe_pending then closes the shared gate. The test waits on events, never on sleeps, until run_wrapper's own
    loop has polled at least twice after the gate closed, then releases the process. os.killpg must never have been
    called, and the released process makes run_wrapper return rc 0.
    """

    def test_gate_closing_does_not_signal_the_running_process(self):
        loop_started = threading.Event()
        gate_closed = threading.Event()
        released = threading.Event()
        polls_after_gate = []
        killpg_calls = []
        result = {}
        real_command = controller_github.command

        class RunningProc:
            pid = 5151

            def poll(self):
                # Still running until the test releases it. Each poll after the gate closed is one loop pass.
                loop_started.set()
                if gate_closed.is_set():
                    polls_after_gate.append(1)
                    if len(polls_after_gate) >= 2:
                        released.set()
                return 0 if released.is_set() else None

            def wait(self, timeout=None):
                return 0

        def fake_command(argv, **kwargs):
            if len(argv) > 1 and argv[1] == str(self.worker.state.wrapper):
                if argv[-1] == "--observe-pending":
                    return observed("settled", [])
                raise AssertionError(f"unexpected wrapper call {argv[-1:]}")
            return real_command(argv, **kwargs)

        real_popen = m.subprocess.Popen

        def fake_popen(argv, *args, **kwargs):
            # Only the wrapper's run is the running fake; git and other spawns keep the real Popen.
            if len(argv) > 1 and argv[1] == str(self.worker.state.wrapper):
                return RunningProc()
            return real_popen(argv, *args, **kwargs)

        def run_alpha():
            with patch.object(m.subprocess, "Popen", side_effect=fake_popen), \
                 patch.object(controller_github, "command", side_effect=fake_command), \
                 patch.object(self.worker.execution, "memory_gate"), patch.object(self.worker.state, "env", return_value={}), \
                 patch.object(self.worker.execution, "drain_group"), patch.object(self.worker.stall, "stall_check", return_value=None), \
                 patch.object(self.worker.budget, "request_fresh_root"), \
                 patch.object(m.os, "killpg", side_effect=lambda pgid, sig: killpg_calls.append((pgid, sig))):
                result["rc"] = self.worker.execution.run_wrapper("PROMPT", "issue", 7)[0]

        runner = threading.Thread(target=run_alpha)
        runner.start()
        self.assertTrue(loop_started.wait(30), "alpha's process is running inside run_wrapper's loop")

        other = controller_worker.ProjectWorker({"name": "beta", "repo": "example-owner/beta", "directory": str(self.base / "beta"),
                                 "project_owner": "example-owner", "project_number": 2},
                                {"state_dir": str(self.state), "poll_seconds": 300,
                                 "wrapper": "/tmp/guard", "opencode": "/tmp/opencode"},
                                threading.Event(), threading.Lock())
        self.addCleanup(other.close)
        other.state.quota.release_model_resolver = lambda: MODEL_TUPLE
        other.state.quota.legacy_model_resolver = lambda: MODEL_TUPLE

        def other_command(argv, **kwargs):
            if len(argv) > 1 and argv[1] == str(self.worker.state.wrapper) and argv[-1] == "--observe-pending":
                return observed("stopped", ["provider.rate-limit"], turns=["msg_beta"])
            return real_command(argv, **kwargs)

        with patch.object(controller_github, "command", side_effect=other_command):
            other.execution.observe_pending()
        self.assertTrue(self.worker.state.quota.blocked(), "beta's failure closed the shared gate")
        gate_closed.set()

        # The loop's own polls are the test's clock: wait until it has polled twice after the gate closed, or until
        # the run has ended (a signalled run ends without further polls, and the signal check below still fails).
        released.wait(60)
        runner.join(timeout=60)
        self.assertEqual(killpg_calls, [], "a running process is never signalled when the gate closes")
        self.assertFalse(runner.is_alive(), "run_wrapper returned once the process ended")
        self.assertGreaterEqual(len(polls_after_gate), 2, "run_wrapper polled at least twice after the gate closed")
        self.assertEqual(result.get("rc"), 0, "the released process returns rc 0")


class StoppedRootEvidence(AccountingBase):
    """Item 3: stopped_root_complete refuses only quota-type evidence; generic evidence retires with no paid turn."""

    def observed_stopped(self, error_type):
        return {"state": "stopped", "evidence": [{"session_id": ROOT_ID, "turn_id": "msg_a", "error_type": error_type}],
                "text": "", "attempt_id": ROOT_ID}

    def test_generic_evidence_retires_when_the_phase_is_complete(self):
        with patch.object(self.worker.gates, "code_evidence_complete", return_value=True), \
             patch.object(self.worker.execution, "retire_root") as retire:
            self.assertTrue(self.worker.stopped_root_complete(self.observed_stopped("provider.auth"), "issue", 7, None))
            retire.assert_called_once()

    def test_quota_evidence_refuses_and_keeps_the_root(self):
        with patch.object(self.worker.gates, "code_evidence_complete", return_value=True), \
             patch.object(self.worker.execution, "retire_root") as retire:
            self.assertFalse(self.worker.stopped_root_complete(self.observed_stopped("provider.rate-limit"),
                                                               "issue", 7, None))
            retire.assert_not_called()


class ObservationWarning(AccountingBase):
    """Item 2: observe_pending accepts any non-empty string type; an empty or non-string type is refused; the warning
    names sanitized distinct types only and says new AI work is paused until the availability check succeeds."""

    def test_generic_type_is_accepted_and_the_warning_names_it(self):
        with self.assertLogs(controller_base.LOG, level="WARNING") as logs:
            with self.fake_wrapper_observation(observed("stopped", ["provider.auth", "provider.auth"], turns=["a", "b"])):
                self.worker.execution.observe_pending()
        text = "\n".join(logs.output)
        self.assertIn("provider.auth", text)
        self.assertIn("new AI work is paused until the availability check succeeds", text)

    def test_empty_or_non_string_type_is_refused(self):
        for bad in ("", None, 7):
            with self.subTest(error_type=bad):
                row = {"session_id": ROOT_ID, "turn_id": "msg_x", "error_type": bad, "provider_id": MODEL_TUPLE[0],
                       "model_id": MODEL_TUPLE[1], "variant": MODEL_TUPLE[2]}
                text = json.dumps({"state": "stopped", "evidence": [row], "text": "", "attempt_id": ROOT_ID,
                                   "unresolved_identities": [], "malformed_identities": []})
                with self.fake_wrapper_observation(text):
                    with self.assertRaises(m.ControllerError):
                        self.worker.execution.observe_pending()

    def test_warning_names_sanitized_types_only(self):
        hostile = "bad type with spaces and\nnewlines"
        with self.assertLogs(controller_base.LOG, level="WARNING") as logs:
            with self.fake_wrapper_observation(observed("stopped", [hostile], turns=["a"])):
                self.worker.execution.observe_pending()
        text = "\n".join(logs.output)
        self.assertNotIn("bad type", text)
        self.assertNotIn("\n", logs.output[0])
        self.assertIn("unrecognized", text)


if __name__ == "__main__":
    unittest.main()
