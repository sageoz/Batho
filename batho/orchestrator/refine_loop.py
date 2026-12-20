"""Supervised refinement trial — ``batho refine`` (val_bpb spec EX-*/PB-*/WF-*).

The supervisor owns execution, evaluation, scoring, publication, budgets,
and the ledger. The proposing agent's only write surface is
``.batho/agent/plugins/*.yaml``: it reads the work item, writes ONE
proposal, and stops — it never invokes the evaluator, writes the journal,
publishes, or extends its own budget (EX-2).

**The skill is the loop.** There is no long-running supervisor process to
poll: the agent runs one trial per proposal via ``run_refine_trial`` and
reads the typed outcome. Loop-level state therefore lives in the JOURNAL,
not in a process — the budget is the cumulative trial time recorded in the
ledger, and the stall detector counts consecutive non-accepted attempts.
Both survive process restarts and work identically under any coding agent
that can run the CLI and write plugin YAML.

One trial (``run_refine_trial``):

    0. PRE-INVOCATION GATE  budget check from the journal BEFORE any work
                            (EX-3); exhausted ⇒ typed `budget_exhausted`
                            stop (raising budget_minutes in config is the
                            explicit human reset)
    1. BASELINE             fresh eval of the live artifact (persisted
                            refinement_score from the latest run; the
                            lifecycle commands keep it current — PL-7)
    2. CANDIDATE            plugin-dir hash scan vs the LATEST recorded
                            state (last attempt's ruleset hashes or the
                            latest ``apply_published`` publication —
                            task-20 RB-1); no diff ⇒ no pending proposal
                            — with K consecutive non-accepts in the
                            journal ⇒ typed `stalled` stop, otherwise
                            the work item is (re-)emitted
    3. EVALUATE (isolated)  copy the artifact to a scratch generation,
                            apply there with the FULL effective ruleset,
                            score on the scratch run's own enrich output
                            (PB-1) — the live artifact is untouched
    4. ACCEPT?              evaluate_acceptance (EC-2): protected metrics
                            do not regress AND a target axis improves by
                            >= min_delta; stale pins ⇒ recompute signal
    5. DECIDE               shadow: record + report, live artifact never
                            mutated. apply: publish = deterministic
                            re-apply on live + score-equality verify
                            (PB-2); rejection flips the candidate files
                            to ``state: discarded`` (RB-1) so the
                            ruleset converges to the accepted state
    6. LEDGER (once)        one ``attempt`` record at the decision point
                            (PL-2) — crash-before-append self-heals
                            because evaluation is deterministic and
                            publish is idempotent

``mode: apply`` is gated by ``refinement_loop.unattended_enabled`` (CF-3);
the default is shadow. Level-D community adjudication stays outside this
loop (comp.md §5.2).
"""

from __future__ import annotations

import hashlib
import re
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from batho.utils.file_io import InterProcessLock, write_atomically
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="orchestrator.refine_loop")

SCRATCH_DIRNAME = ".batho-scratch"


def _acquire_mutation_lock(root: Path) -> tuple[InterProcessLock | None, str]:
    from batho.modules.storage.arrow_bundle.paths import batho_lock_path

    lock_path = batho_lock_path(root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock = InterProcessLock(lock_path)
    try:
        lock.__enter__()
    except RuntimeError as exc:
        LOGGER.warning("refine_lock_contended", error=str(exc))
        return None, str(exc)
    return lock, ""

# Target axes the metadata loop may optimize (val_bpb spec VB-2): plugins
# write metadata/tags/category — they cannot resolve stubs, and community
# structure moves only via Level-D adjudication.
TARGET_AXES = frozenset({"noise", "miscat", "taxonomy", "fitness"})

_TERMINAL_STATUSES = frozenset(
    {"baseline", "accepted", "rejected", "crashed", "rolled_back"}
)


@dataclass
class RefineLoopOptions:
    root: Path
    mode: str | None = None          # None = config default (shadow)
    budget_minutes: float | None = None
    keep_scratch: bool = False
    json_output: bool = False


@dataclass
class RefineTrialResult:
    success: bool
    message: str = ""
    outcome: str = ""                # accepted | rejected | no_proposal | crashed | ...
    attempt_id: str = ""
    val_bpb_before: float | None = None
    val_bpb_after: float | None = None
    reason: str = ""
    details: dict[str, Any] = field(default_factory=dict)


def _refinement_cfg(root: Path) -> dict[str, Any]:
    from batho.core.config.loader import get_config_with_root

    cfg = get_config_with_root(root).get("refinement_loop") or {}
    if hasattr(cfg, "model_dump"):
        cfg = cfg.model_dump()
    return dict(cfg)


def _hash_text(path: Path) -> str:
    try:
        return hashlib.sha256(
            path.read_text(encoding="utf-8").encode("utf-8")
        ).hexdigest()[:16]
    except OSError:
        return ""


def scan_plugin_hashes(root: Path) -> dict[str, str]:
    """name → sha256[:16] for every plugin file in the agent layer (the
    candidate-detection key: any diff vs the latest recorded state —
    attempt or apply_published — means a pending proposal)."""
    from batho.modules.agent_layer import plugins_dir

    d = plugins_dir(root)
    out: dict[str, str] = {}
    if d.is_dir():
        for pattern in ("*.yaml", "*.yml"):
            for p in sorted(d.glob(pattern)):
                out[p.name] = _hash_text(p)
    return out


def _read_attempts(root: Path) -> list[dict[str, Any]]:
    from batho.modules.agent_layer import ATTEMPT_OP
    from batho.modules.agent_layer.journal import read_journal

    return [e for e in read_journal(root) if e.get("op") == ATTEMPT_OP]


def _attempt_ruleset_hashes(payload: dict[str, Any]) -> dict[str, str]:
    """Recorded ruleset hashes from one ``attempt`` payload —
    ``inputs.ruleset_hashes`` when present, else the ``proposal.files``
    list (seeded/legacy entries record only the latter)."""
    inputs = payload.get("inputs")
    recorded = inputs.get("ruleset_hashes") if isinstance(inputs, dict) else None
    if isinstance(recorded, dict):
        return {str(name): str(digest) for name, digest in recorded.items()}
    proposal = payload.get("proposal")
    files = proposal.get("files") if isinstance(proposal, dict) else None
    if not isinstance(files, list):
        return {}
    return {
        str(f["file"]): str(f["sha256"])
        for f in files
        if isinstance(f, dict) and "file" in f and "sha256" in f
    }


def _baseline_source_meta(
    kind: str,
    entry: dict[str, Any],
    payload: dict[str, Any],
    baseline: dict[str, str],
) -> dict[str, Any]:
    source: dict[str, Any] = {"kind": kind, "hash_count": len(baseline)}
    entry_id = entry.get("entry_id") or entry.get("id") or payload.get("entry_id")
    if entry_id:
        source["entry_id"] = str(entry_id)
    attempt_id = payload.get("attempt_id") or entry.get("attempt_id")
    if attempt_id:
        source["attempt_id"] = str(attempt_id)
    recorded_at = (
        entry.get("applied_at")
        or entry.get("recorded_at")
        or payload.get("recorded_at")
    )
    if recorded_at:
        source["recorded_at"] = str(recorded_at)
    return source


def _baseline_entry_state(
    entries: list[dict[str, Any]],
) -> tuple[dict[str, str], dict[str, Any]]:
    from batho.modules.agent_layer import APPLY_PUBLISHED_OP, ATTEMPT_OP

    baseline: dict[str, str] = {}
    source: dict[str, Any] = {"kind": "none", "hash_count": 0}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        op = entry.get("op")
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            payload = {}
        if op == ATTEMPT_OP:
            baseline = _attempt_ruleset_hashes(payload)
            source = _baseline_source_meta("attempt", entry, payload, baseline)
        elif op == APPLY_PUBLISHED_OP:
            hashes = payload.get("plugin_hashes")
            if isinstance(hashes, dict):
                baseline = {
                    str(name): str(digest) for name, digest in hashes.items()
                }
                source = _baseline_source_meta(
                    "apply_published", entry, payload, baseline
                )
    return baseline, source


def _candidate_baseline(root: Path) -> dict[str, str]:
    """Latest recorded plugin-hash state across BOTH journal entry kinds
    (task-20 RB-1): ``attempt`` entries record the ruleset a trial
    evaluated; ``apply_published`` entries record what a refine_apply /
    plugins-apply publication put on disk. The entry at the greatest
    journal position wins (latest wins — the journal is append-only, so
    ties are impossible), which makes a plugin published between the
    baseline anchor and a trial ALREADY-PUBLISHED: never a trial
    candidate, never flipped by RB-1. Journals without
    ``apply_published`` entries reduce to the last attempt's hashes —
    detection identical to the pre-task-20 behavior."""
    from batho.modules.agent_layer.journal import read_journal

    return _baseline_entry_state(read_journal(root))[0]


def _diff_candidates(
    current_hashes: dict[str, str], baseline: dict[str, str]
) -> dict[str, str]:
    """The trial candidate set (task-20 RB-1): plugin files whose current
    hash differs from the baseline. A file matching the baseline is
    already-published/known — never a candidate, so the RB-1 discard flip
    can never touch it. Sorted keys (determinism)."""
    return {
        name: digest
        for name, digest in sorted(current_hashes.items())
        if baseline.get(name) != digest
    }


def detect_pending_candidates(root: Path) -> dict[str, str]:
    """Public candidate detection (task-20 RB-1) — exactly the set the
    trial loop evaluates and, on rejection, flips: plugin files whose
    current hash differs from the latest recorded state across
    ``attempt`` and ``apply_published`` journal entries. Empty result ⇒
    no pending proposal. Exposed so tests and tooling assert the
    detection path directly instead of inferring it from full trials."""
    return _diff_candidates(scan_plugin_hashes(root), _candidate_baseline(root))


def _read_journal_safe(
    root: Path,
) -> tuple[list[dict[str, Any]], bool]:
    from batho.modules.agent_layer import journal_path
    from batho.modules.agent_layer.journal import read_journal_file

    path = journal_path(root)
    try:
        if not path.is_file():
            return [], False
        return read_journal_file(path), True
    except (OSError, UnicodeError, ValueError, TypeError, AttributeError):
        return [], False


def candidate_state(root: Path) -> dict[str, Any]:
    """Public read-only candidate state (spec 02 ME-4): pending plugin
    candidates and the journal baseline source behind them. Missing,
    unreadable, empty, or corrupt journals degrade to ``kind: "none"``
    with every current plugin file pending — never an exception, never a
    write."""
    from batho.modules.agent_layer import plugins_dir

    root_path = Path(root)
    current_hashes = scan_plugin_hashes(root_path)
    entries, journal_available = _read_journal_safe(root_path)
    baseline_hashes, baseline_source = _baseline_entry_state(entries)
    pending_hashes = _diff_candidates(current_hashes, baseline_hashes)
    plugin_dir_path = plugins_dir(root_path)
    try:
        plugin_dir = (
            plugin_dir_path.resolve().relative_to(root_path.resolve()).as_posix()
        )
    except (OSError, ValueError):
        plugin_dir = str(plugin_dir_path)
    return {
        "pending_files": sorted(pending_hashes),
        "pending_hashes": pending_hashes,
        "plugin_dir": plugin_dir,
        "baseline_source": baseline_source,
        "journal_available": journal_available,
    }


def _latest_eval(root: Path) -> dict[str, Any] | None:
    """Fresh ground truth (WF-1 step 1): the persisted refinement_score of
    the latest run — the lifecycle commands keep it current (PL-7). Falls
    back to a full re-scan when the artifact predates the score."""
    from batho.modules.storage.arrow_bundle.bundle import BathoBundle
    from batho.modules.storage.arrow_bundle.paths import resolve_bundle_dir

    if not resolve_bundle_dir(root).exists():
        return None
    db = BathoBundle(root)
    try:
        run_uuid = db.get_latest_run_id()
        if run_uuid is None:
            return None
        internal = db.get_run_internal_id(run_uuid)
        if internal is None:
            return None
        artifacts = db.get_run_artifacts(internal) or {}
        recorded = artifacts.get("refinement_score")
        if isinstance(recorded, dict) and recorded.get("val_bpb") is not None:
            return recorded
        from batho.modules.enrich.report import collect_enrich_artifacts

        fresh = collect_enrich_artifacts(db, internal, run_uuid, root)
        return fresh.get("refinement_score")
    finally:
        db.close()


def _copy_scratch(root: Path, attempt_id: str) -> Path:
    """Isolated evaluation generation (PB-1): a private copy of the
    artifact + config; the candidate plugins ride along inside the copied
    agent layer, so the scratch apply uses the FULL effective ruleset —
    identical to a real apply by construction."""
    from batho.modules.storage.arrow_bundle.paths import batho_lock_path

    scratch_root = root / SCRATCH_DIRNAME / attempt_id
    lock_path = batho_lock_path(root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with InterProcessLock(lock_path):
        if scratch_root.exists():
            shutil.rmtree(scratch_root)
        scratch_root.mkdir(parents=True)
        cfg_src = root / "batho.yaml"
        if cfg_src.exists():
            shutil.copy2(cfg_src, scratch_root / "batho.yaml")
        shutil.copytree(root / ".batho", scratch_root / ".batho")
    return scratch_root


def _scratch_evaluate(
    root: Path, attempt_id: str, keep_scratch: bool
) -> tuple[dict[str, Any] | None, str, str]:
    """Apply the candidate on the scratch generation and score it there.

    Returns (eval_record, scratch_run_uuid, message). The scratch apply's
    own enrich pass computes the score through the same lifecycle path a
    real apply uses (PL-7) — preview and apply are identical by
    construction (WF-3).
    """
    from batho.orchestrator.plugins_apply import (
        PluginsApplyOptions,
        run_plugins_apply,
    )

    scratch_root = _copy_scratch(root, attempt_id)
    try:
        result = run_plugins_apply(
            PluginsApplyOptions(root=scratch_root, dry_run=False)
        )
        if not result.success:
            return None, "", result.message
        eval_record = _latest_eval(scratch_root)
        return eval_record, result.run_uuid or "", result.message
    finally:
        if not keep_scratch:
            shutil.rmtree(scratch_root, ignore_errors=True)
            # Leave NO residue: the attempt dir's parent (.batho-scratch/)
            # is removed too when empty — every trial used to leave an
            # empty scratch folder at the repo root.
            try:
                (root / SCRATCH_DIRNAME).rmdir()
            except OSError:
                pass  # non-empty (keep_scratch residue or a concurrent trial)


def _set_plugin_state(path: Path, state: str, reason: str) -> None:
    """Flip a plugin file's lifecycle ``state`` (RB-1) — text-level edit so
    the author's comments survive; the journal stays the authoritative
    decision record."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        LOGGER.warning("plugin_state_flip_failed", path=str(path), error=str(exc))
        return
    state_line = f"state: {state}"
    reason_line = f'state_reason: "{reason}"'
    has_state = re.search(r"^state:\s*\S", text, flags=re.M)
    has_reason = re.search(r"^state_reason:\s*\S", text, flags=re.M)
    if has_state:
        text = re.sub(r"^state:\s*.*$", state_line, text, count=1, flags=re.M)
    if has_reason:
        text = re.sub(r"^state_reason:\s*.*$", reason_line, text, count=1, flags=re.M)
    if not has_state or not has_reason:
        lines = text.splitlines(keepends=True)
        insert: list[str] = []
        if not has_state:
            insert.append(state_line + "\n")
        if not has_reason:
            insert.append(reason_line + "\n")
        insert_at = len(lines)
        for idx, line in enumerate(lines):
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or stripped == "---":
                continue
            insert_at = idx
            break
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines[insert_at:insert_at] = insert
        text = "".join(lines)
    try:
        ok = write_atomically(path, text)
    except OSError as exc:
        LOGGER.warning("plugin_state_flip_failed", path=str(path), error=str(exc))
        return
    if not ok:
        LOGGER.warning(
            "plugin_state_flip_failed",
            path=str(path),
            error="atomic write returned false",
        )


def _record_attempt(
    root: Path,
    *,
    attempt_id: str,
    iteration: int,
    declared_target: str,
    hypothesis: str,
    plugin_hashes: dict[str, str],
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    status: str,
    reason: str,
    run_uuid: str,
    scratch_run_uuid: str,
    elapsed_min: float,
) -> None:
    """One ``attempt`` record, appended ONCE at the decision point (PL-2)."""
    from batho.core.config.loader import get_config_with_root
    from batho.modules.agent_layer import ATTEMPT_OP
    from batho.modules.agent_layer.journal import append_journal_entries

    payload: dict[str, Any] = {
        "attempt_id": attempt_id,
        "iteration": iteration,
        "declared_target": declared_target,
        "hypothesis": hypothesis,
        "proposal": {
            "files": [
                {"file": name, "sha256": digest}
                for name, digest in sorted(plugin_hashes.items())
            ]
        },
        "inputs": {
            "ruleset_hashes": dict(sorted(plugin_hashes.items())),
            "evaluator_version": (after or before or {}).get(
                "evaluator_version", ""
            ),
            "journal_head": len(_read_attempts(root)),
        },
        "eval": after or before or {},
        "eval_before": before or {},
        "decision": {"status": status, "reason": reason},
        "runs": {"scratch_run_uuid": scratch_run_uuid, "published_run_uuid": run_uuid},
        "cost": {"elapsed_min": round(elapsed_min, 2), "llm_calls": 0},
    }
    try:
        append_journal_entries(
            root,
            [
                {
                    "op": ATTEMPT_OP,
                    "payload": payload,
                    "source_file": "batho refine",
                    "run_uuid": run_uuid or scratch_run_uuid,
                    "member_digest": None,
                    "member_ids": [],
                }
            ],
        )
    except Exception as exc:
        # Journal-after-durable-write posture: a failed append is a logged
        # warning — the next deterministic trial re-evaluates and re-records
        # (crash-before-append self-heals; PB-4).
        LOGGER.warning("journal_append_failed", error=str(exc))


def _emit_work_item(eval_record: dict[str, Any] | None) -> str:
    """The proposal request the agent reads (EX-2): top target-axis gap."""
    if not eval_record:
        return "no evaluation available — run `batho build` first."
    gaps = eval_record.get("gaps_firing") or []
    targetable = [g for g in gaps if any(a in g for a in TARGET_AXES)] or gaps
    top = targetable[0] if targetable else "none"
    return (
        f"work item: close gap `{top}` — read `.batho/review/review.md` "
        "§Gaps for samples and the suggested rule shape, write ONE plugin "
        "YAML into `.batho/agent/plugins/` (gen_<gap-slug>.yaml), then "
        "re-run `batho refine`."
    )


def run_refine_trial(options: RefineLoopOptions) -> RefineTrialResult:
    """One supervised trial (WF-1). Shadow by default; ``mode: apply``
    requires ``unattended_enabled`` (CF-3)."""
    root = options.root.resolve()
    started = time.monotonic()
    cfg = _refinement_cfg(root)
    mode = options.mode or str(cfg.get("mode", "shadow"))
    if mode == "apply" and not bool(cfg.get("unattended_enabled", False)):
        return RefineTrialResult(
            success=False,
            message=(
                "mode: apply requires refinement_loop.unattended_enabled "
                "(CF-3) — it may only be enabled after the readiness tests "
                "(val_bpb.md §9) pass; shadow mode is the safe default."
            ),
        )
    budget_min = float(
        options.budget_minutes
        if options.budget_minutes is not None
        else cfg.get("budget_minutes", 45.0)
    )
    recovery_reserve = float(cfg.get("recovery_budget_pct", 10.0)) / 100.0
    # Pre-invocation gate (EX-3): the reserve stays available for recovery.
    usable_min = budget_min * (1.0 - recovery_reserve)

    from batho.core.config.loader import get_config_with_root

    get_config_with_root(root)  # validate config before any work
    attempts = _read_attempts(root)
    iteration = len(attempts)

    # Budget gate from the JOURNAL (skill-driven loop — EX-3): there is no
    # long-running supervisor process; the agent runs one trial per
    # proposal, so the wall-clock budget is the cumulative trial time
    # recorded in the ledger. Raising budget_minutes in config is the
    # explicit human reset — a guardrail against runaway, not a security
    # boundary (the security boundary is shadow mode + unattended_enabled).
    used_min = sum(
        float((e.get("payload", {}).get("cost") or {}).get("elapsed_min") or 0.0)
        for e in attempts
    )
    if used_min >= usable_min:
        return RefineTrialResult(
            success=True,
            outcome="budget_exhausted",
            message=(
                f"budget exhausted — {used_min:.1f} of {usable_min:.1f} usable "
                f"minutes recorded in the ledger. Raise "
                f"refinement_loop.budget_minutes (config) to continue."
            ),
            val_bpb_before=(_latest_eval(root) or {}).get("val_bpb"),
            details={"used_min": round(used_min, 2), "budget_min": usable_min},
        )

    baseline = _latest_eval(root)
    if baseline is None:
        return RefineTrialResult(
            success=False,
            message="No artifact run found — run `batho build` first.",
        )

    current_hashes = scan_plugin_hashes(root)

    # Iteration 0 baseline (WF-1): anchor best-so-far with the current
    # state and the current ruleset hashes — candidate detection compares
    # against these, so an unchanged plugin dir yields "no pending
    # proposal" from the very first trial.
    if not attempts:
        lock, lock_err = _acquire_mutation_lock(root)
        if lock is None:
            return RefineTrialResult(
                success=False,
                outcome="locked",
                message=lock_err,
                val_bpb_before=baseline.get("val_bpb"),
            )
        try:
            _record_attempt(
                root,
                attempt_id=f"att_{uuid.uuid4().hex[:8]}",
                iteration=0,
                declared_target="",
                hypothesis="baseline — current state anchored",
                plugin_hashes=current_hashes,
                before=baseline,
                after=baseline,
                status="baseline",
                reason="baseline",
                run_uuid="",
                scratch_run_uuid="",
                elapsed_min=(time.monotonic() - started) / 60.0,
            )
        finally:
            lock.__exit__(None, None, None)
        return RefineTrialResult(
            success=True,
            outcome="no_proposal",
            message=(
                f"baseline recorded — val_bpb {baseline.get('val_bpb')}. "
                f"{_emit_work_item(baseline)}"
            ),
            val_bpb_before=baseline.get("val_bpb"),
            details={"gaps_firing": baseline.get("gaps_firing") or []},
        )

    # Candidate detection (task-20 RB-1): the comparison baseline is the
    # LATEST recorded state across both journal entry kinds — a plugin
    # published via refine_apply between the baseline anchor and this
    # trial is already-published, never bundled into the candidate set
    # (and never flipped by RB-1 on rejection).
    baseline_hashes = _candidate_baseline(root)
    candidates = _diff_candidates(current_hashes, baseline_hashes)
    if current_hashes == baseline_hashes:
        # Stall detector (WF-4), journal-derived so it works across
        # process invocations: K consecutive rejected/crashed attempts
        # with nothing pending ⇒ Stalled. A NEW candidate (hash diff)
        # always gets its trial — the streak only fires when the same
        # state keeps being re-proposed, and an acceptance resets it.
        drift_k = int((cfg.get("stall") or {}).get("drift_k", 3))
        streak = 0
        for entry in reversed(attempts):
            status = (entry.get("payload", {}).get("decision") or {}).get("status")
            if status in ("rejected", "crashed"):
                streak += 1
            else:
                break
        if streak >= drift_k:
            return RefineTrialResult(
                success=True,
                outcome="stalled",
                message=(
                    f"stalled — {streak} consecutive non-accepted attempts "
                    f"with no pending proposal. Revise the approach "
                    f"(different gap, different rule shape) or stop and "
                    f"report residuals. {_emit_work_item(baseline)}"
                ),
                val_bpb_before=baseline.get("val_bpb"),
                details={
                    "streak": streak,
                    "drift_k": drift_k,
                    "gaps_firing": baseline.get("gaps_firing") or [],
                },
            )
        return RefineTrialResult(
            success=True,
            outcome="no_proposal",
            message=(
                "no pending proposal — plugin dir matches the latest "
                "recorded ruleset (attempt or apply_published). "
                f"{_emit_work_item(baseline)}"
            ),
            val_bpb_before=baseline.get("val_bpb"),
            details={"gaps_firing": baseline.get("gaps_firing") or []},
        )

    attempt_id = f"att_{uuid.uuid4().hex[:8]}"
    try:
        scratch_eval, scratch_run_uuid, scratch_msg = _scratch_evaluate(
            root, attempt_id, options.keep_scratch
        )
    except RuntimeError as exc:
        LOGGER.warning("refine_scratch_lock_contended", error=str(exc))
        return RefineTrialResult(
            success=False,
            outcome="locked",
            message=str(exc),
            val_bpb_before=baseline.get("val_bpb"),
        )
    elapsed = (time.monotonic() - started) / 60.0
    if scratch_eval is None:
        lock, lock_err = _acquire_mutation_lock(root)
        if lock is None:
            return RefineTrialResult(
                success=False,
                outcome="locked",
                message=lock_err,
                val_bpb_before=baseline.get("val_bpb"),
            )
        try:
            _record_attempt(
                root,
                attempt_id=attempt_id,
                iteration=iteration,
                declared_target="",
                hypothesis="",
                plugin_hashes=current_hashes,
                before=baseline,
                after=None,
                status="crashed",
                reason=f"scratch_evaluation_failed:{scratch_msg[:200]}",
                run_uuid="",
                scratch_run_uuid="",
                elapsed_min=elapsed,
            )
        finally:
            lock.__exit__(None, None, None)
        return RefineTrialResult(
            success=False,
            outcome="crashed",
            message=f"scratch evaluation failed: {scratch_msg}",
            val_bpb_before=baseline.get("val_bpb"),
        )

    from batho.modules.enrich.scoring import evaluate_acceptance

    # Declared target = argmax improvement among the plugin-actionable
    # axes (VB-2); the skill asks the agent to declare it in the
    # hypothesis — the engine verifies the predicate against ALL
    # protected metrics regardless of the declaration.
    before_components = baseline.get("components") or {}
    after_components = scratch_eval.get("components") or {}
    deltas = {
        axis: round(
            before_components.get(axis, 0.0) - after_components.get(axis, 0.0),
            6,
        )
        for axis in sorted(TARGET_AXES)
        if axis in before_components and axis in after_components
    }
    declared_target = max(deltas, key=lambda k: deltas[k]) if deltas else ""
    accepted, reason = evaluate_acceptance(
        baseline, scratch_eval, declared_target, cfg
    )

    lock, lock_err = _acquire_mutation_lock(root)
    if lock is None:
        return RefineTrialResult(
            success=False,
            outcome="locked",
            message=lock_err,
            val_bpb_before=baseline.get("val_bpb"),
        )
    try:
        published_run_uuid = ""
        if accepted and mode == "apply":
            from batho.orchestrator.plugins_apply import (
                PluginsApplyOptions,
                run_plugins_apply,
            )

            publish = run_plugins_apply(PluginsApplyOptions(root=root, dry_run=False))
            published_run_uuid = publish.run_uuid or ""
            live_eval = _latest_eval(root)
            if live_eval is None or live_eval.get("val_bpb") != scratch_eval.get(
                "val_bpb"
            ):
                # PB-2 verification failed — deterministic engine must
                # reproduce the scratch score; a mismatch is an integrity
                # event, recorded as crashed and surfaced (never silently
                # accepted).
                accepted = False
                reason = "publish_verification_mismatch"
                status = "crashed"
            else:
                status = "accepted"
        elif accepted:
            # Shadow: publication deferred — the next lifecycle apply picks the
            # accepted candidate up (recorded in the attempt payload).
            status = "accepted"
            reason += " (shadow: publication deferred)"
        else:
            status = "rejected"
            # RB-1: a rejected candidate must not silently apply on the next
            # lifecycle apply — flip its files to discarded with the reason.
            # ONLY the candidate set (task-20): files matching the latest
            # baseline (e.g. published via refine_apply between the anchor
            # and this trial) are not candidates and are never touched. The
            # dir resolves through the same helper the hash scan uses, so the
            # flip writes exactly where candidate detection reads.
            from batho.modules.agent_layer import plugins_dir

            pdir = plugins_dir(root)
            for name in sorted(candidates):
                path = pdir / name
                if _hash_text(path) != baseline_hashes.get(name):
                    _set_plugin_state(
                        path, "discarded", f"rejected: {reason} (attempt {attempt_id})"
                    )
            # Record the POST-flip hashes: the state flip changes file content,
            # and the next trial's candidate detection compares against what is
            # recorded here — recording pre-flip hashes would re-detect the
            # discarded file as a fresh candidate every trial.
            current_hashes = scan_plugin_hashes(root)

        elapsed = (time.monotonic() - started) / 60.0
        _record_attempt(
            root,
            attempt_id=attempt_id,
            iteration=iteration,
            declared_target=declared_target,
            hypothesis="",
            plugin_hashes=current_hashes,
            before=baseline,
            after=scratch_eval,
            status=status,
            reason=reason,
            run_uuid=published_run_uuid,
            scratch_run_uuid=scratch_run_uuid,
            elapsed_min=elapsed,
        )
    finally:
        lock.__exit__(None, None, None)
    outcome = (
        "accepted" if accepted else ("crashed" if status == "crashed" else "rejected")
    )
    return RefineTrialResult(
        success=True,
        outcome=outcome,
        attempt_id=attempt_id,
        val_bpb_before=baseline.get("val_bpb"),
        val_bpb_after=scratch_eval.get("val_bpb"),
        reason=reason,
        message=(
            f"{outcome}: val_bpb {baseline.get('val_bpb')} → "
            f"{scratch_eval.get('val_bpb')} ({reason}); target={declared_target}"
        ),
        details={
            "mode": mode,
            "declared_target": declared_target,
            "deltas": deltas,
            "gaps_firing": scratch_eval.get("gaps_firing") or [],
            "usable_budget_min": round(usable_min, 2),
            "elapsed_min": round(elapsed, 2),
        },
    )

