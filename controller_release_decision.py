"""Tool-free release model runs: preflight, prompt, quota evidence and the parsed answer."""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import urllib.parse

import ai_quota
import github_api
import release_policy as releases
import storage
import controller_base
import controller_quota
import controller_activation

# Returned by the release-decision evidence reader for a present but malformed native variant.
_MALFORMED_RELEASE_VARIANT = object()

# `opencode debug agents --standalone` starts a private server; bounded, and killed with its whole process group.
PREFLIGHT_TIMEOUT_SECONDS = 120


def _sigterm_exit(returncode: int | None) -> bool:
    """True when a child ended by SIGTERM. Popen reports -15; the OpenCode CLI (a shell-visible exit) reports 143 (#338).

    Matches the convention in managed_runtime.py (`returncode in (0, 128 + signum, -signum)`).
    """
    return returncode in (-signal.SIGTERM, 128 + signal.SIGTERM)


class ReleaseDecision:
    """Asks the release model, without tools, for a release decision or text."""

    def __init__(self,state):
        self.state=state

    def decision_model_ref(self) -> str | None:
        """The provider/model every release AI call runs on, or None when no usable model exists.

        release_decision_model when the operator set it; otherwise the orchestrator role's model in controller.db;
        otherwise the managed config's default model. The call never falls back to OpenCode's own default, which
        the operator did not choose.
        """
        return controller_quota.release_decision_ref(self.state.state_home,self.state.global_cfg)

    def release_ai_pause(self) -> bool:
        """#127: release AI calls (decision, version, notes) wait while no paid run may start.

        An unassigned native role pauses them through roles_unassigned_reason (one notice per hour). So does a release
        model that is not usable. No call is made and no retry or failure is recorded. Deterministic release work
        (verify) is not affected, because the callers only ask this when AI is allowed.
        """
        reason = self.state.roles_unassigned_reason()
        if reason is not None:
            self.state.activity.note("ai_unavailable", detail=reason)
            return True
        if self.decision_model_ref() is None:
            detail = ("release AI calls paused: no usable model (set release_decision_model, "
                      "assign the orchestrator role, or set a default model in the managed config)")
            self.state.notice("release-ai-model", detail + "; work resumes on the next cycle.")
            # A release-only cause: it holds no owned task (that is `ai_unavailable` for the native roles above).
            self.state.activity.note("release_waiting", detail=detail)
            return True
        return False

    def ai_text(self, prompt: str, title: str) -> str:
        """Run the tool-less release decision call and consume OpenCode's structured JSONL output.

        New paid calls take the same cross-process admission lock as coordinator writes, through Popen only.
        Quota classification requires a typed CLI error and current-session native evidence; prose and stderr
        are never interpreted as failures. Callers check release_ai_pause first, so a missing model here is a
        refusal (a failure counted by the caller), never a call without --model.
        """
        timeout=int(self.state.global_cfg.get("release_decision_timeout_seconds",300))
        argv=[self.state.openc,"run","--standalone","--archived","--format","json",
              "--agent",releases.DECISION_AGENT]
        configured_model=self.decision_model_ref()
        if configured_model is None:
            raise controller_base.ControllerError("release AI model is not usable")
        argv+=["--model",configured_model]
        argv+=["--title",f"{self.state.name} {title}",prompt]
        with self.decision_scratch() as scratch:
            gh_config=scratch/"gh-config"
            gh_config.mkdir()
            env=releases.decision_environment(dict(os.environ),str(gh_config))
            self.ensure_decision_agent_preflight(scratch)
            # Hold the shared lock only across admission and process creation. Never wait for the CLI under it.
            with ai_quota.paid_admission(self.state.state_home/storage.DB_NAME) as admitted:
                if self.state.stop.is_set():
                    # #338: refused because the controller is stopping. An operator stop, not a failure: no release:0.
                    raise github_api.Stopped("controller stopping; release AI call not started")
                if not admitted or controller_activation.drain_requested(self.state.state_home,self.state.lock_path):
                    raise controller_base.ControllerError("release decision call refused by shared quota or shutdown drain")
                try:
                    proc=subprocess.Popen(argv,cwd=str(scratch),env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                                          text=True,start_new_session=True)
                except OSError as exc:
                    raise controller_base.ControllerError(f"release decision call could not start: {exc}") from exc
            try:
                out,err=proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                self._kill_decision_group(proc)
                raise controller_base.ControllerError(f"release decision call timed out after {timeout}s") from None
            records=self._decision_jsonl(out or "")
            if proc.returncode!=0:
                if _sigterm_exit(proc.returncode) and not self.state.stop.is_set():
                    # #338: `systemctl stop` signals the controller and the child together (KillMode=control-group), so
                    # the child can exit -SIGTERM just before the controller's stop is set. Wait briefly for it.
                    self.state.stop.wait(controller_base.STOP_SIGNAL_GRACE_SECONDS)
                if self.state.stop.is_set() and _sigterm_exit(proc.returncode):
                    # #338: the controller is stopping and killed this call. That is an operator stop, not a release
                    # failure: raise Stopped (a BaseException), so no caller records release:0 or AI failure state.
                    # A successful reply is never reached here; a child failure without a stop keeps its handling below.
                    raise github_api.Stopped("controller stopping; release AI call killed by the stop")
                quota_error=self._decision_quota_error(records)
                if quota_error:
                    session_id=quota_error["session_id"]
                    evidence=self._decision_native_quota(scratch,session_id,quota_error["error_type"],configured_model)
                    # configured_model is the effective pin (release_decision_model, else the orchestrator or managed model).
                    source_id=f"release-decision:{self.state.name}"
                    if evidence is _MALFORMED_RELEASE_VARIANT:
                        # A present but malformed native variant is never attributable: fail closed under
                        # the sticky marker so no release or paid resolver can clear it.
                        self.state.quota.report_project_observation(source_id,session_id,[],[],malformed=[session_id])
                    elif evidence is None:
                        # The CLI supplied typed quota evidence and a unique current session, but model
                        # attribution could not be verified. Preserve the gate rather than downgrade it.
                        self.state.quota.report_unresolved(source_id,session_id,[session_id])
                    else:
                        provider_id,model_id,variant,terminal_id=evidence
                        self.state.quota.report_failures(source_id,[{"model":(provider_id,model_id,variant),
                                                               "terminal_id":terminal_id}],
                                                   resolves_legacy=True)
                    raise controller_base.ControllerError("release decision call hit structured AI execution error "
                                          f"{controller_quota._sanitized_error_type(quota_error['error_type'])}")
                raise controller_base.ControllerError(f"release decision call failed rc={proc.returncode}")
            # stdout is JSONL; reconstruct only native text parts, preserving their exact text.
            text=self._decision_text(records)
            if text is None:
                raise controller_base.ControllerError("release decision call returned malformed structured output")
            return text

    @staticmethod
    def _decision_jsonl(output: str) -> list[dict]:
        """Parse complete OpenCode JSONL records; ignore blank lines, fail closed on malformed records."""
        records=[]
        for line in output.splitlines():
            if not line.strip():
                continue
            try:
                row=json.loads(line)
            except (TypeError,ValueError):
                return []
            if not isinstance(row,dict):
                return []
            records.append(row)
        return records

    @staticmethod
    def _decision_text(records: list[dict]) -> str | None:
        parts=[]
        for row in records:
            part=row.get("part")
            if row.get("type")=="text" and isinstance(part,dict) and part.get("type")=="text":
                text=part.get("text")
                if not isinstance(text,str):
                    return None
                parts.append(text)
        return "".join(parts) if parts else None

    @staticmethod
    def _decision_quota_error(records: list[dict]) -> dict | None:
        """Return the last typed AI execution error of a single native CLI session, never text/stderr matches.

        Any non-empty native error type counts. Mixed types inside one session are allowed; errors split across
        sessions are not attributable and return None.
        """
        errors=[]
        for row in records:
            error=row.get("error")
            session_id=row.get("sessionID")
            error_type=error.get("type") if isinstance(error,dict) else None
            if (row.get("type")=="error" and isinstance(session_id,str) and session_id
                    and isinstance(error_type,str) and error_type):
                errors.append({"session_id":session_id,"error_type":error_type})
        sessions={row["session_id"] for row in errors}
        return errors[-1] if len(sessions)==1 else None

    def _decision_native_quota(self, scratch: Path, session_id: str, error_type: str,
                               pinned_model: str | None) -> tuple[str,str,str] | None:
        """Verify exact standalone scratch/session and retrieve the failed turn's native model evidence.

        `pinned_model` is the provider/model ai_text passed with --model for this call (decision_model_ref).
        """
        try:
            quoted=urllib.parse.quote(session_id,safe="")
            response=self._decision_api(scratch,f"/api/session/{quoted}")
            session=response.get("data") if isinstance(response,dict) else None
            if not isinstance(session,dict) or session.get("id")!=session_id:
                return None
            location=session.get("location")
            directory=location.get("directory") if isinstance(location,dict) else None
            if not isinstance(directory,str) or Path(directory).resolve()!=scratch.resolve():
                return None
            page=self._decision_api(scratch,f"/api/session/{quoted}/message")
            messages=page.get("data") if isinstance(page,dict) else page
            if not isinstance(messages,list) or any(not isinstance(row,dict) for row in messages):
                return None
            # Messages are newest-first. The archived terminal idle record must itself carry this exact
            # CLI failure type, and its immediately preceding turn segment supplies the assistant identity.
            idle_index=next((i for i,row in enumerate(messages) if row.get("type")=="idle"),None)
            if idle_index is None:
                return None
            idle=messages[idle_index]
            native_error=idle.get("error")
            if not isinstance(native_error,dict) or native_error.get("type")!=error_type:
                return None
            older_idle=next((i for i in range(idle_index+1,len(messages))
                             if messages[i].get("type")=="idle"),len(messages))
            assistant=next((row for row in messages[idle_index+1:older_idle]
                            if row.get("type")=="assistant" and isinstance(row.get("model"),dict)),None)
            assistant_model=assistant.get("model") if assistant else None
            if isinstance(assistant_model,dict) and ai_quota.variant_of(assistant_model) is None:
                return _MALFORMED_RELEASE_VARIANT
            identity=ai_quota.ref_identity(assistant_model)
            if identity is None:
                # A non-default variant on the assistant ref is ambiguous; it is never resolved
                # from the configured model. Only a clean, variant-less ref may fall back to the session.
                session_model=session.get("model")
                if isinstance(session_model,dict) and ai_quota.variant_of(session_model) is None:
                    return _MALFORMED_RELEASE_VARIANT
                if ai_quota.ref_identity(session_model) is None:
                    return None
                if ai_quota.variant_of(session_model) != ai_quota.DEFAULT_VARIANT:
                    # A valid non-default session variant is never attributed to the configured default model.
                    return _MALFORMED_RELEASE_VARIANT
                # Explicit --model pins this run, but only accept it after native session ownership is proven.
                pinned=controller_quota._split_model_ref(pinned_model)
                if pinned is None:
                    return None
                provider_id,model_id=pinned
                if (session_model.get("providerID"),session_model.get("id")) != (provider_id,model_id):
                    return None
                identity=(provider_id,model_id,ai_quota.DEFAULT_VARIANT)
            provider_id,model_id,variant=identity
            turn_id=idle.get("id")
            if not isinstance(turn_id,str) or not turn_id:
                return None
            return provider_id,model_id,variant,f"{session_id}/{turn_id}/{error_type}"
        except (OSError,ValueError,TypeError,RuntimeError,subprocess.SubprocessError):
            return None

    def _decision_api(self, scratch: Path, path: str):
        """Read only the native archived session through OpenCode's CLI API, in its exact call cwd."""
        result=subprocess.run([self.state.openc,"api","GET",path],cwd=str(scratch),
                              stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,timeout=30,check=False)
        if result.returncode:
            raise RuntimeError("OpenCode native session evidence unavailable")
        return json.loads(result.stdout)

    @contextlib.contextmanager
    def decision_scratch(self):
        """A private 0700 scratch directory under the controller's project state, removed after the call.

        Never a shared temporary directory: OpenCode reads project configuration from its working directory.
        """
        root=self.state.pdir/"decision-scratch"
        root.mkdir(parents=True,exist_ok=True)
        os.chmod(root,0o700)
        scratch=Path(tempfile.mkdtemp(prefix="autocontroller-ai-",dir=str(root)))
        os.chmod(scratch,0o700)
        try:
            yield scratch
        finally:
            shutil.rmtree(scratch,ignore_errors=True)

    def ensure_decision_agent_preflight(self, scratch: Path) -> None:
        """Before every decision call: the controller-owned agent must be present and deny-all (non-AI check).

        Not cached: the listing is cheap and the OpenCode install or config can change between calls.
        A refusal raises ControllerError, which backs off `release:0` like any other decision failure.
        """
        env=releases.decision_environment(dict(os.environ),str(scratch/"gh-config"))
        (scratch/"gh-config").mkdir(exist_ok=True)
        # Own process group, as for the decision call: a timeout kills the server child too, not only the leader.
        try:
            proc=subprocess.Popen([self.state.openc,"debug","agents","--standalone"],cwd=str(scratch),env=env,
                                  stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,start_new_session=True)
        except OSError as exc:
            reason=f"agent listing failed: {exc}"
        else:
            try:
                out,_=proc.communicate(timeout=PREFLIGHT_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                self._kill_decision_group(proc)
                reason=f"agent listing timed out after {PREFLIGHT_TIMEOUT_SECONDS}s"
            else:
                if proc.returncode!=0 and _sigterm_exit(proc.returncode):
                    if not self.state.stop.is_set():
                        # #338: the listing can exit -SIGTERM just before the controller's stop is set (signal ordering).
                        self.state.stop.wait(controller_base.STOP_SIGNAL_GRACE_SECONDS)
                    if self.state.stop.is_set():
                        # #338: the controller is stopping and killed the listing. An operator stop, not a refusal: no
                        # notice and no release:0.
                        raise github_api.Stopped("controller stopping; agent listing killed by the stop")
                reason=None if proc.returncode==0 else f"agent listing rc={proc.returncode}"
                if reason is None:
                    reason=releases.decision_agent_preflight(out or "")
        if reason is not None:
            self.state.notice("release-decision-preflight",f"release decisions refused: {reason}")
            raise controller_base.ControllerError(f"release decision preflight refused: {reason}")

    @staticmethod
    def _kill_decision_group(proc: subprocess.Popen) -> None:
        """SIGKILL the decision call's process group, then reap the leader without blocking."""
        try:
            os.killpg(proc.pid,signal.SIGKILL)
        except OSError:
            pass
        try:
            proc.communicate(timeout=10)
        except (subprocess.TimeoutExpired,OSError,ValueError):
            pass

    def release_decision(self, facts: dict) -> str | None:
        """Classify with one tiny call; malformed or failed replies return None (fail closed)."""
        days=int(self.state.release_cfg.get("maintenance_days",14))
        minimum=int(self.state.release_cfg.get("maintenance_min_renovate_prs",3))
        text=self.ai_text(releases.decision_prompt(facts,days,minimum),"release decision")
        return releases.parse_decision(text)
