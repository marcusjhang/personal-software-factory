"""Self-audit / health check.

The factory checks its own health before it is trusted to change anything. This
is deliberately a factory mechanism, not an external script: ``psf audit`` is the
thing the periodic loop runs, and later the improvement controller requires a
green audit before it will promote a candidate.

Checks
- ledger:    hash chain verifies (tamper/gap detection)
- factory:   factory.yml compiles
- integrity: every recorded transition is legal; READY/HANDOFF require a
             matching, digest-bound approval
- benchmark: the process still catches what a single pass misses, without
             regression
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .bench import run_benchmark
from .events import EventLog
from .schema import FactoryError, load as load_factory
from .state import TERMINAL, TRANSITIONS, Workflow

OK, WARN, FAIL = "ok", "warn", "fail"


@dataclass
class Check:
    name: str
    status: str
    detail: str


@dataclass
class AuditReport:
    checks: list[Check] = field(default_factory=list)

    def add(self, name: str, status: str, detail: str) -> None:
        self.checks.append(Check(name, status, detail))

    @property
    def failures(self) -> list[Check]:
        return [c for c in self.checks if c.status == FAIL]

    @property
    def healthy(self) -> bool:
        return not self.failures

    def to_dict(self) -> dict[str, Any]:
        return {"healthy": self.healthy,
                "checks": [{"name": c.name, "status": c.status, "detail": c.detail} for c in self.checks]}


def _legal(from_state: str, to_state: str) -> bool:
    if to_state == "BLOCKED":
        return from_state not in TERMINAL and from_state != "BLOCKED"
    return to_state in TRANSITIONS.get(from_state, ())


def audit_ledger(log: EventLog, wf: Workflow) -> list[Check]:
    checks: list[Check] = []
    ok, msg = log.verify_chain()
    checks.append(Check("ledger.chain", OK if ok else FAIL, msg))

    ids = log.work_ids()
    illegal, unapproved = [], []
    for wid in ids:
        w = wf.fold(wid)
        blocked_from = None
        for t in w.transitions:
            a, b = t.split("->")
            if not (_legal(a, b) or (a == "BLOCKED" and b == blocked_from)):      # unblocking goes back to where it was
                illegal.append(f"{wid}:{t}")
            if b == "BLOCKED":
                blocked_from = a
        if w.state in ("READY", "BUILD", "VERIFY", "REVIEW", "HANDOFF", "DONE"):
            if not (w.spec_digest and w.approval_digest == w.spec_digest):
                unapproved.append(f"{wid}:{w.state}")
    checks.append(Check("state.illegal_transitions", OK if not illegal else FAIL,
                        "none" if not illegal else ", ".join(illegal[:5])))
    checks.append(Check("state.digest_bound_approval", OK if not unapproved else FAIL,
                        "all approved work items are digest-bound" if not unapproved
                        else "missing/mismatched approval: " + ", ".join(unapproved[:5])))
    checks.append(Check("ledger.work_items", OK, f"{len(ids)} work item(s)"))
    return checks


def audit_orphans(log: EventLog, wf: Workflow, durability_path: Path) -> Check:
    """Mid-delivery items whose lease is gone, expired, or held by a dead process:
    a run died. They can be resumed."""
    from .durability import LEGACY_OWNER_GRACE, Durability, owner_alive
    from .foreman import RESUMABLE

    orphans = []
    dur = Durability(durability_path) if durability_path.exists() else None
    try:
        for wid in log.work_ids():
            w = wf.fold(wid)
            if w.state not in RESUMABLE:
                continue
            held = dur.lease(wid) if dur else None
            alive = owner_alive(held["owner"]) if held else None
            if alive and "@" not in held["owner"] and held["expires_at"] < dur.clock() - LEGACY_OWNER_GRACE:
                alive = False  # legacy owner id, long expired: pid may be reused
            if held is None or alive is False or (alive is None and held["expires_at"] < dur.clock()):
                orphans.append(f"{wid}:{w.state}")
    finally:
        if dur:
            dur.close()
    if not orphans:
        return Check("state.orphaned", OK, "no interrupted items")
    return Check("state.orphaned", WARN,
                 f"{len(orphans)} interrupted (no live lease; `psf resume <id>`): " + ", ".join(orphans[:5]))


def _revision_check(repo_root: Path) -> tuple[str, str, str]:
    """Report the pinned factory revision and whether the lock is self-consistent."""
    from .scaffold import digest, read_lock

    lock = read_lock(repo_root)
    if lock is None:
        return ("factory.revision", WARN, "no psf.lock.json (run `psf upgrade` to pin it)")
    if not lock.base:
        return ("factory.revision", WARN, "lock has no template base")
    cur = digest(lock.base)
    if lock.template_digest != cur:
        return ("factory.revision", WARN,
                f"lock/base mismatch ({lock.template_digest[:19]} vs {cur[:19]})")
    return ("factory.revision", OK, f"pinned {lock.revision} @ {cur[:19]}")


def run_audit(factory_path: str | Path = "factory", ledger_path: str | Path = ".psf/factory.db",
              *, include_bench: bool = True) -> AuditReport:
    report = AuditReport()

    fp = Path(factory_path)
    if fp.exists():
        try:
            f = load_factory(fp)
            report.add("factory.compile", OK, f"{f.name} runner={f.runner} max_attempts={f.max_attempts}")
        except FactoryError as e:
            report.add("factory.compile", FAIL, str(e).splitlines()[0])
    else:
        report.add("factory.compile", WARN, f"no factory at {fp} (run `psf init`)")

    report.add(*_revision_check(fp.parent if fp.is_dir() else Path(".")))

    lp = Path(ledger_path)
    if lp.exists():
        log = EventLog(lp)
        try:
            wf = Workflow(log)
            for c in audit_ledger(log, wf):
                report.add(c.name, c.status, c.detail)
            c = audit_orphans(log, wf, lp.with_name("durability.db"))
            report.add(c.name, c.status, c.detail)
        finally:
            log.close()
    else:
        report.add("ledger.chain", WARN, f"no ledger at {lp}")

    if include_bench:
        try:
            r = run_benchmark()
            status = OK if (r.factory_pass == r.total and r.factory_pass >= r.baseline_pass) else FAIL
            report.add("benchmark.non_regression", status,
                       f"baseline {r.baseline_rate:.0%} -> factory {r.factory_rate:.0%} ({r.factory_pass}/{r.total})")
        except Exception as e:  # noqa: BLE001 - audit must never crash the caller
            report.add("benchmark.non_regression", FAIL, f"benchmark error: {e}")

        # Guardrails and harness adapters are part of health: run their suites.
        from .adaptereval import run_adapter_eval
        from .guardeval import run_guardrail_eval

        for name, suite in (("guardrails.suite", run_guardrail_eval),
                            ("adapters.suite", run_adapter_eval)):
            try:
                r = suite()
                report.add(name, OK if r["failed"] == 0 else FAIL, f"{r['passed']}/{r['total']} passed")
            except Exception as e:  # noqa: BLE001
                report.add(name, FAIL, f"suite error: {e}")
    return report
