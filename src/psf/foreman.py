"""The foreman: the orchestration loop.

Routes a goal through the lifecycle, delegating to specialist agents, while the
:class:`Workflow` controller enforces gates. The foreman never writes state
directly; it proposes steps the controller validates.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path

from .adapters.common import decision_word
from .agents import AgentResult, AgentTask, Runner, agent_record, build_runner
from .durability import Fenced, owner_alive, owner_name
from .classifier import Classifier, build_classifier
from .schema import Factory
from .state import GateError, WorkItem, Workflow
from .supervisor import SupervisorState, evidence_bundle, supervise_step
from . import procs, verifygate
from .workspace import Workspace, worktree_problem

LEASE_TTL_SECONDS = 3600
# States an interrupted run can be resumed from (the approved spec is kept).
RESUMABLE = frozenset({"READY", "BUILD", "VERIFY", "REVIEW"})
# Before the build there is no worktree to read the run's options from, so these also need them in the ledger.
EARLY = frozenset({"TRIAGE", "SPEC"})


def resumable(work: WorkItem) -> bool:
    return work.state in RESUMABLE or (work.state in EARLY and work.options is not None)


@dataclass
class RunResult:
    work: WorkItem
    diff: str = ""
    verify_passed: bool = False
    findings: list[str] | None = None


def last_words(text) -> str:
    said = " ".join(str(text or "no reason given").split())
    return said if len(said) <= 300 else "..." + said[-300:]        # an error names its cause last


def agent_failure(role: str, result: AgentResult) -> str:
    return f"the {role} agent failed: {last_words(result.summary)}"


class Foreman:
    def __init__(self, factory: Factory, workflow: Workflow, runner: Runner | None = None,
                 durability=None, classifier: Classifier | None = None):
        self.factory = factory
        self.wf = workflow
        self.runner = runner or build_runner(factory)
        self.durability = durability  # optional Durability: lease + effect ledger
        self.classifier = classifier
        if self.classifier is None and factory.supervisor_enabled:
            self.classifier = build_classifier(factory.classifier)
        self._sup_state: SupervisorState | None = None
        self._lease: tuple[str, int] | None = None
        self.work_id = ""        # of the item that run() made

    def run(self, goal: str, *, work_id: str | None = None, approve: bool = True,
            repo: str | Path | None = None, use_git: bool = False, finish: bool = True,
            commit: bool = False) -> RunResult:
        work = self.wf.create(goal, work_id, max_attempts=self.factory.max_attempts)
        self.work_id, goal = work.id, work.goal        # the goal as the ledger has it
        self._log_agent(work.id)
        approver = self._spec_approver(approve)
        self.wf.log.append("RunOptions", {"git": use_git, "commit": commit, "approver": approver,
                                          "supervisor": self.factory.classifier.get("provider", "mock") if self.classifier else ""},
                           actor="foreman", work_id=work.id)
        self._acquire(work.id)
        try:
            return self._run(work, goal, approver=approver, repo=repo, use_git=use_git, finish=finish,
                             commit=commit)
        finally:
            self._release(work.id)

    def _spec_approver(self, approve: bool) -> str:
        """Who approves the spec of this run; "" is nobody yet, so it waits for the owner. In YOLO mode the policy
        does; in HITL it needs the owner (or the flag). Decided once, at the start: a resume must not decide again."""
        if self.factory.autonomous:
            return "policy:auto:yolo"
        if not self.factory.spec_approval:
            return "policy:auto"
        return "owner" if approve else ""

    # -- lease ----------------------------------------------------------------

    def _acquire(self, work_id: str, *, take_dead: bool = False) -> None:
        """Fenced lease: only one worker may advance a serialized work item. With
        ``take_dead`` a lease whose owner process has died is ended and re-claimed
        at a higher epoch, so the dead worker can never write again."""
        self._lease = None
        if self.durability is None:
            return
        held = self.durability.lease(work_id) if take_dead else None
        if held and owner_alive(held["owner"]) is False and not procs.wait_for_guards(held["owner"]):
            raise GateError(f"the agent of the stopped run of {work_id} is still ending; try again in a minute")
        owner = owner_name()
        epoch = self.durability.claim(work_id, owner, ttl=LEASE_TTL_SECONDS)
        if epoch is None and take_dead:
            held = self.durability.lease(work_id)
            if held and owner_alive(held["owner"]) is False:
                self.durability.expire(work_id, held["owner"], held["epoch"])
                epoch = self.durability.claim(work_id, owner, ttl=LEASE_TTL_SECONDS)
                if epoch is not None:
                    self.wf.log.append("LeaseTakenOver", {"from": held["owner"], "epoch": held["epoch"]},
                                       actor="foreman", work_id=work_id)
        if epoch is None:
            held = self.durability.lease(work_id) or {}
            raise GateError(f"{work_id} is already leased by {held.get('owner', 'another worker')}")
        self._lease = (owner, epoch)

    def _acquire_unchanged(self, work: WorkItem) -> None:
        """The lease for a resume. The item was read before the lease was ours, so another resume may have finished it since."""
        self._acquire(work.id, take_dead=True)
        now = self.wf.fold(work.id)
        if now.transitions != work.transitions:
            self._release(work.id)
            raise GateError(f"{work.id} went on to {now.state} in another run; see `psf status {work.id}`")

    def _log_agent(self, work_id: str) -> None:
        """Which agent does this run, so that `psf resume` goes on with the same one."""
        self.wf.log.append("AgentChosen", agent_record(self.factory), actor="foreman", work_id=work_id)

    def _hold(self, work_id: str) -> None:
        """Renew the lease before a write; a worker that lost it is fenced off."""
        if self.durability is None or not self._lease:
            return
        owner, epoch = self._lease
        if not self.durability.renew(work_id, owner, epoch, ttl=LEASE_TTL_SECONDS):
            raise Fenced(f"{work_id}: lease epoch {epoch} lost to a newer worker; stopping without writing")

    def _release(self, work_id: str) -> None:
        if self.durability is not None and self._lease:
            self.durability.release(work_id, *self._lease)
        self._lease = None

    def _role_prompt(self, role: str) -> str:
        try:
            return self.factory.agent(role).prompt or ""
        except Exception:  # noqa: BLE001 - optional; factories may omit roles
            return ""

    def _run(self, work: WorkItem, goal: str, *, approver: str, repo, use_git: bool,
             finish: bool, commit: bool = False) -> RunResult:
        if work.state == "INTAKE":
            work = self.wf.transition(work, "TRIAGE", actor="foreman")
        if work.state == "TRIAGE":
            triage = self.runner.run(AgentTask("triage", goal,
                                               context={"prompt": self._role_prompt("triage")}))
            self._hold(work.id)
            if not triage.ok:
                reason = agent_failure("triage", triage)
                work = self.wf.transition(work, "BLOCKED", actor="foreman", reason=reason)
                return RunResult(work, findings=[reason])
            if triage.output.get("decision") == "reject":
                reason = f"the triage agent rejected the goal: {last_words(triage.output.get('reason') or triage.summary)}"
                work = self.wf.transition(work, "REJECTED", actor="foreman", reason=reason)
                return RunResult(work, findings=[reason])
            work = self.wf.transition(work, "SPEC", actor="foreman")

        spec_res = self.runner.run(AgentTask("spec", goal, context={"prompt": self._role_prompt("spec")}))
        self._hold(work.id)
        if not spec_res.ok:
            reason = agent_failure("spec", spec_res)
            work = self.wf.transition(work, "BLOCKED", actor="foreman", reason=reason)
            return RunResult(work, findings=[reason])
        spec = spec_res.output or {"title": goal}
        work = self.wf.record_spec(work, spec, actor="spec")

        # Gate: READY requires an approval bound to the spec digest.
        if not approver:
            return RunResult(work)  # durable wait in SPEC_REVIEW
        work = self.wf.approve_spec(work, approver=approver)

        seed = repo if (repo is not None and not use_git and self.factory.verify_commands) else None
        ws = Workspace.create(work.id, repo=repo, use_git=use_git, seed_from=seed)
        work = self.wf.transition(work, "BUILD", actor="foreman")
        return self._deliver(work, goal, ws, use_git=use_git, finish=finish, commit=commit)

    def _last_build_failed(self, work_id: str) -> bool:
        builds = [e for e in self.wf.log.for_work(work_id) if e.type == "BuildCompleted"]
        return bool(builds) and builds[-1].payload.get("ok") is False

    def resume(self, work_id: str, *, repo: str | Path | None = None, use_git: bool = False,
               finish: bool = True, commit: bool = False) -> RunResult:
        """Continue an interrupted item from where it stopped. From READY, BUILD, VERIFY or REVIEW it
        keeps its approved spec; from TRIAGE or SPEC it goes on with the options of the run. The lease is re-acquired at a higher
        epoch (taking over only from a dead owner), so a stale worker is fenced."""
        work = self.wf.fold(work_id)
        if not resumable(work):
            hint = {"HANDOFF": "use `psf handoff`",
                    "BLOCKED": "use `psf unblock` first",
                    "SPEC_REVIEW": "approve the spec or start a new run"}.get(work.state, "start a new run")
            raise GateError(f"{work_id} is {work.state}, not resumable ({hint})")
        if work.state in EARLY:
            options = work.options or {}
            self._acquire_unchanged(work)
            try:
                self.wf.log.append("WorkResumed", {"from_state": work.state, "epoch": (self._lease or (None, None))[1],
                                                   "workspace_kept": False}, actor="foreman", work_id=work_id)
                self._log_agent(work_id)
                commit = commit or bool(options.get("commit"))
                return self._run(work, work.goal, approver=str(options.get("approver") or ""), repo=repo,
                                 use_git=use_git or commit or bool(options.get("git")), finish=finish, commit=commit)
            finally:
                self._release(work_id)
        if not (work.spec_digest and work.approval_digest == work.spec_digest):
            raise GateError(f"{work_id}: no approval bound to the current spec; not resuming")
        self._acquire_unchanged(work)
        try:
            self._hold(work_id)
            wt = Path(repo).resolve() / ".psf" / "worktrees" / work_id if repo is not None else None
            have_wt = bool(use_git and wt is not None and wt.exists())
            seed = repo if (repo is not None and not use_git and self.factory.verify_commands) else None
            ws = Workspace.create(work_id, repo=repo, use_git=use_git, seed_from=seed)
            self.wf.log.append("WorkResumed", {"from_state": work.state, "epoch": (self._lease or (None, None))[1],
                                               "workspace_kept": have_wt},
                               actor="foreman", work_id=work_id)
            self._log_agent(work_id)
            if work.state == "READY":
                work = self.wf.transition(work, "BUILD", actor="foreman", reason="resume")
            elif work.state in ("VERIFY", "REVIEW") and (not have_wt or self._last_build_failed(work_id)):
                # The built artifact lived in a workspace that is gone, or the build never
                # finished: rebuild it, but only within the retry budget.
                why = "the last build failed" if have_wt else "workspace lost"
                if work.attempts >= work.max_attempts:
                    work = self.wf.transition(work, "BLOCKED", actor="foreman",
                                              reason=f"resume: {why} and retry budget exhausted; start a new run")
                    if not use_git:
                        ws.cleanup()
                    return RunResult(work, findings=[f"{why} and retry budget exhausted; start a new run"])
                work = self.wf.transition(work, "BUILD", actor="foreman",
                                          reason=f"resume: {why}; rebuild")
            findings: list[str] = []
            v = work.verification or {}
            if work.state == "BUILD" and v and not v.get("passed"):
                findings = [str(f) for f in v.get("findings", []) or []]
            return self._deliver(work, goal=work.goal, ws=ws, use_git=use_git, finish=finish,
                                 commit=commit, findings=findings, elapsed=active_seconds(self.wf.log, work_id))
        finally:
            self._release(work_id)

    def _deliver(self, work: WorkItem, goal: str, ws: Workspace, *, use_git: bool, finish: bool,
                 commit: bool, findings: list[str] | None = None, elapsed: float = 0.0) -> RunResult:
        """One delivery cycle from BUILD, VERIFY or REVIEW: build -> verify (quorum)
        -> review. A review that requests changes loops back into build until it is
        approved or the retry budget is exhausted (BLOCKED)."""
        started = time.monotonic() - elapsed  # a resumed item keeps its earlier time
        budget = self.factory.max_minutes

        def late() -> bool:
            return bool(budget) and (time.monotonic() - started) > budget * 60

        findings = list(findings or [])
        diff = ""
        try:
            cmds = self.factory.verify_commands
            if cmds and work.state == "BUILD" and any(verifygate.command_is_vacuous(ws.path, c) for c in cmds):
                findings.append("advisory: verify_command passes on the pristine baseline — it may not verify this change (R1)")
            while True:
                if late():
                    findings.append(f"advisory: wall-clock budget {budget:g} min exceeded")
                    self._hold(work.id)
                    work = self.wf.transition(work, "BLOCKED", actor="foreman",
                                              reason="budget:max_minutes")
                    break
                while work.state in ("BUILD", "VERIFY") and not late():
                    if work.state == "BUILD":
                        build = self.runner.run(AgentTask(
                            "implement", goal, workspace=ws.path, attempt=work.attempts,
                            feedback=work.review_request() + findings,
                            context={"spec": work.spec,
                                     "acceptance": (work.spec or {}).get("acceptance", []),
                                     "prompt": self._role_prompt("implement")},
                        ))
                        self._hold(work.id)
                        work = self.wf.record_build(work, build.output.get("artifact_digest", ""),
                                                    summary=build.summary, actor="implement",
                                                    ok=build.ok)
                        if not build.ok:        # half a build is not worth verifying; keep what the last verifier said
                            findings = [f for f in findings if not f.startswith("the implement agent failed: ")]
                            findings.append(agent_failure("implement", build))
                            work = self.wf.record_verification(work, False, findings=findings, actor="foreman")
                            continue
                    passed, findings = True, []
                    for _ in range(self.factory.verify_quorum):
                        verify = self.runner.run(AgentTask("verify", goal, workspace=ws.path,
                                                           context={"spec": work.spec,
                                                                    "prompt": self._role_prompt("verify")}))
                        vpassed = bool(verify.output.get("passed", verify.ok))
                        vfindings = [str(f) for f in (verify.output.get("findings", []) or [])]
                        # Policy: advisory findings never fail a verification (the
                        # verifier prompt says the same). Don't let the model's bare
                        # boolean bounce verified work on cosmetics alone.
                        if not vpassed and vfindings and all(
                                f.lower().startswith("advisory") for f in vfindings):
                            vpassed = True
                            vfindings.append("advisory: verifier returned fail on advisory-only "
                                             "findings; treated as pass")
                        if not verify.ok and verify.output.get("passed", True):     # it gave no verdict, or one it takes back
                            vpassed = False
                            vfindings.append(agent_failure("verify", verify))
                        passed = passed and vpassed
                        for f in vfindings:
                            if f not in findings:
                                findings.append(f)
                    # Deterministic gate(s): run the project's own check(s) (e.g. tests).
                    for cmd in cmds:
                        rc, out = verifygate.run(ws.path, cmd)
                        ok_cmd = rc == 0
                        passed = passed and ok_cmd
                        if not ok_cmd:
                            findings.append(f"verify_command failed ({cmd}): {'...' * (len(out) > 300)}{out[-300:] or f'exit code {rc}, no output'}")
                    # Gate reachability: integration changes need a connecting check (R3).
                    diff_now = ws.diff()
                    findings += ["advisory: " + w for w in verifygate.verify_reachability(
                        diff_now, cmds, has_env=any((ws.path / f).exists() for f in (".env", "env", "credentials.json")))]
                    findings += ["advisory: " + d for d in verifygate.dead_logic_under_test(diff_now)]
                    self._hold(work.id)
                    work = self.wf.record_verification(work, passed, findings=findings, actor="verify")
                    if work.state == "BUILD" and self.classifier is not None:
                        work, findings = self._supervise(work, goal, ws, findings)
                    if work.state != "BUILD":
                        break  # REVIEW (verified) or BLOCKED (budget/supervisor)
                if work.state in ("BUILD", "VERIFY"):
                    continue  # out of time: blocked at the top
                if work.state != "REVIEW":
                    break
                review = self.runner.run(AgentTask("review", goal, workspace=ws.path,
                                                   context={"artifact": work.artifact_digest,
                                                            "spec": work.spec,
                                                            "prompt": self._role_prompt("review")}))
                decision = decision_word(review.output.get("decision"))
                if review.ok and not decision:
                    said = str(review.output.get("decision"))[:60]
                    review = AgentResult(False, review.output, summary=f"no clear decision in the review (decision: {said}): {str(review.summary)[-200:]}")
                if not review.ok:
                    self._hold(work.id)
                    findings.append(agent_failure("review", review))
                    work = self.wf.transition(work, "BLOCKED", actor="foreman", reason=findings[-1])
                    break
                notes = str(review.output.get("notes", "") or "").strip()
                blocking = bool(review.output.get("blocking", False))
                # Review is ADVISORY by default: it only blocks when it explicitly
                # sets blocking=true AND names the defect. Independent verification
                # is the gate; review cannot silently veto verified-correct work.
                if decision != "approve" and (not blocking or not notes):
                    findings.append(
                        "advisory: review requested changes without a blocking, actionable verdict; treated as approve")
                    decision = "approve"
                self._hold(work.id)
                work = self.wf.record_review(work, decision, notes=notes, actor="review")
                if work.state != "BUILD":
                    break  # HANDOFF (approved) or BLOCKED (budget after revise)
            diff = ws.diff()
            if commit and use_git and work.state == "HANDOFF":
                self._hold(work.id)
                work = commit_handoff(self.wf, work, ws, goal, findings, hold=lambda: self._hold(work.id))
            elif use_git and work.state == "HANDOFF" and ws.repo is not None:
                problem = worktree_problem(ws.path, ws.repo, ws.branch or "")
                if problem:     # the agent deleted .git: there is no diff to hand over
                    self._hold(work.id)
                    findings.append(problem)
                    work = self.wf.transition(work, "BLOCKED", actor="foreman", reason=f"handoff: {problem}")
        finally:
            if not use_git:
                ws.cleanup()

        if work.state == "HANDOFF":
            self._hold(work.id)
            self.wf.log.append("HandoffProduced", {"diff": diff[:16000]}, actor="foreman", work_id=work.id)
            if finish:
                work = self.wf.finish(work)

        return RunResult(work, diff=diff,
                         verify_passed=bool(work.verification and work.verification.get("passed")),
                         findings=findings)

    def _supervise(self, work: WorkItem, goal: str, ws: Workspace, findings: list[str]) -> tuple[WorkItem, list[str]]:
        """Consult the advisory supervisor before a retry; record and act on it."""
        cfg = self.factory.supervisor_config
        if self._sup_state is None:
            self._sup_state = SupervisorState(
                max_steers=int(cfg.get("max_steers", 1)),
                max_retries=int(cfg.get("max_retries", 1)),
            )
        st = self._sup_state
        evidence = evidence_bundle(goal=goal, status=work.state, diff=ws.diff(),
                                   output_tail="; ".join(findings)[:2000],
                                   events=[f"attempt {work.attempts}"])
        d = supervise_step(self.classifier, evidence, st, cfg.get("thresholds"))
        self._hold(work.id)
        self.wf.log.append(
            "SupervisorAssessed",
            {"action": d.action, "reason": d.reason,
             "answers": {k: getattr(v, "value", None) for k, v in (d.answers or {}).items()}},
            actor="supervisor", work_id=work.id)
        if d.action == "STEER":
            st.steers += 1
            st.last_action = "STEER"
            msg = f"supervisor: steer ({d.reason}) — address the verification findings"
            findings = findings + [msg]
            # optional live steering: a runner may support mid-run guidance
            if hasattr(self.runner, "steer"):
                try:
                    self.runner.steer(msg)  # type: ignore[attr-defined]
                except Exception:  # noqa: BLE001 - steering is best-effort, advisory
                    pass
            self.wf.log.append("WorkerSteered", {"steers": st.steers}, actor="supervisor", work_id=work.id)
        elif d.action == "RETRY":
            st.retries += 1
            st.last_action = "RETRY"
            self.wf.log.append("WorkerRetried", {"retries": st.retries}, actor="supervisor", work_id=work.id)
        elif d.action in ("STOP", "ESCALATE"):
            self.wf.log.append("WorkerStopped" if d.action == "STOP" else "Escalated",
                               {"reason": d.reason}, actor="supervisor", work_id=work.id)
            work = self.wf.transition(work, "BLOCKED", actor="supervisor", reason=f"supervisor:{d.reason}")
        return work, findings


def commit_handoff(wf, work: WorkItem, ws: Workspace, goal: str,
                   findings: list[str] | None = None, hold=None) -> WorkItem:
    """Commit a HANDOFF item's worktree. Success logs HandoffCommitted; failure moves
    the item to BLOCKED (reason ``handoff:commit_failed``) and keeps the worktree.
    ``hold`` re-checks the caller's lease after the (possibly slow) hooks ran."""
    ok_commit, detail = ws.commit(f"psf {work.id}: {goal}"[:200])
    if hold is not None:
        hold()
    if ok_commit:
        wf.log.append("HandoffCommitted", {"sha": detail, "branch": ws.branch, "empty": not detail,
                                           "dirty_after": ws.dirty()},
                      actor="foreman", work_id=work.id)
        return work
    kept = f" (worktree kept at {ws.path})" if ws.path.exists() else ""
    msg = f"handoff commit failed: {detail}{kept}"
    if findings is not None:
        findings.append(msg)
    return wf.transition(work, "BLOCKED", actor="foreman",
                         reason=f"handoff:commit_failed: {detail[:7000]}{kept}")


def active_seconds(log, work_id: str) -> float:
    """Delivery time already spent on an item: from its first BUILD to its last event,
    leaving out the gaps a run was dead for (each gap ends at LeaseTakenOver/WorkResumed)."""
    from datetime import datetime

    def t(e) -> float:
        return datetime.strptime(e.ts, "%Y-%m-%dT%H:%M:%SZ").timestamp()

    total, prev = 0.0, None
    for e in log.for_work(work_id):
        if prev is None:
            if e.type == "StateChanged" and e.payload.get("to") == "BUILD":
                prev = t(e)
            continue
        now = t(e)
        if e.type not in ("WorkResumed", "LeaseTakenOver"):  # these end a dead gap
            total += max(0.0, now - prev)
        prev = now
    return total
