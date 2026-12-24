"""Per-case streaming multi-stage chain scheduler & state machine (TEAM-273).

Core guarantees:
1. Single logical HIVE batch — zero rows created in ``task_instances`` (no top-level spam).
2. True per-case streaming progression: as soon as Case A completes Stage k (pass + artifact
   flush + sandbox release), Case A immediately enters Stage k+1 without waiting for slower
   cases still in Stage k.
3. Heterogeneous stage resources: each stage independently enforces its own
   ``max_concurrency`` AND (when ``queue_id`` is set) the referenced HIVE specialty queue's
   ``enabled``/``paused``/``max_concurrency`` soft-isolation quota (TEAM-245).
4. Immediate sandbox release: sandbox k is released BEFORE freeing concurrency slots and
   BEFORE enqueuing Stage k+1.
5. Immediate short-circuit on failure / ``reject`` / ``error``: all downstream stages for
   that case are marked ``skipped`` while upstream OBS artifacts stay intact under
   ``tasks/<case_id>/<node_id>/attempt-<NNN>/``.
6. Targeted rerun by case(s) and/or stage: auto-increments ``attempt`` (preserving prior
   attempts), verifies upstream pass for stage > 0, and streams downstream when rerun passes.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import Future as ConcurrentFuture
from datetime import datetime, timezone
import json
import logging
import threading
from typing import Any, Mapping, Optional, Sequence

from ..core.database import get_connection
from .chain_archive import (
    is_batch_auto_streaming_enabled,
    maybe_auto_archive_on_case_pass,
    maybe_auto_flush_on_batch_terminal,
)
from .chain_contracts import (
    ChainValidationError,
    build_case_node_obs_uri,
    build_obs_browser_url,
    derive_traj_uuid,
    sanitize_secret_text,
)
from .chain_executor import (
    StageExecutionContext,
    StageExecutionResult,
    StageRunnerCallable,
    default_stage_runner,
)
from .chain_hive_sandbox import clear_batch_model_key_cache
from .queue_scheduler import OCCUPYING_STATUSES, parse_max_concurrency

logger = logging.getLogger(__name__)

# Dedicated daemon event-loop thread hosting active per-batch streaming drivers.
# Keeps chain execution completely decoupled from ephemeral HTTP/TestClient request loops.
_SCHED_LOOP_LOCK = threading.RLock()
_SCHED_LOOP: Optional[asyncio.AbstractEventLoop] = None
_SCHED_THREAD: Optional[threading.Thread] = None

# Active scheduler futures keyed by batch_id (single coordinator per running batch)
_BATCH_TASKS: dict[str, ConcurrentFuture] = {}
_BATCH_WAKEUPS: dict[str, asyncio.Event] = {}
_BATCH_IN_FLIGHT: dict[str, set[asyncio.Task]] = {}
_BATCH_RESCAN: set[str] = set()
# Pluggable stage runner (tests can override via set_stage_runner for deterministic simulation)
_STAGE_RUNNER: StageRunnerCallable = default_stage_runner


def _get_scheduler_loop_locked() -> asyncio.AbstractEventLoop:
    global _SCHED_LOOP, _SCHED_THREAD
    if _SCHED_LOOP is not None and _SCHED_LOOP.is_running():
        return _SCHED_LOOP
    ready = threading.Event()

    def _run_loop() -> None:
        global _SCHED_LOOP
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        _SCHED_LOOP = loop
        ready.set()
        loop.run_forever()

    t = threading.Thread(target=_run_loop, name="hive-chain-scheduler", daemon=True)
    t.start()
    _SCHED_THREAD = t
    if not ready.wait(timeout=5.0) or _SCHED_LOOP is None:
        raise RuntimeError("hive-chain-scheduler event loop failed to start within 5s")
    return _SCHED_LOOP


def _get_scheduler_loop() -> asyncio.AbstractEventLoop:
    with _SCHED_LOOP_LOCK:
        return _get_scheduler_loop_locked()


def set_stage_runner(runner: Optional[StageRunnerCallable]) -> None:
    """Override the stage runner (pass None to restore default)."""
    global _STAGE_RUNNER
    _STAGE_RUNNER = runner if runner is not None else default_stage_runner


def get_stage_runner() -> StageRunnerCallable:
    return _STAGE_RUNNER


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def _wake_batch(batch_id: str) -> None:
    with _SCHED_LOOP_LOCK:
        loop = _SCHED_LOOP
        ev = _BATCH_WAKEUPS.get(batch_id)
        if loop is not None and loop.is_running() and ev is not None:
            loop.call_soon_threadsafe(ev.set)


def _wake_all_active_batches() -> None:
    """Wake all active batch drivers (e.g., when a cancelled batch or queue update frees slots)."""
    with _SCHED_LOOP_LOCK:
        loop = _SCHED_LOOP
        events = list(_BATCH_WAKEUPS.values())
        if loop is not None and loop.is_running():
            for ev in events:
                loop.call_soon_threadsafe(ev.set)


def wake_batches_for_queue(queue_id: Optional[str] = None) -> None:
    """Best-effort hook for queue updates (PATCH /api/queues) to wake waiting chain drivers immediately."""
    _wake_all_active_batches()


def get_queue_quota_snapshot(conn, queue_id: str) -> dict[str, Any]:
    """Return live queue quota & occupancy snapshot across both ``task_instances`` and native chains."""
    qid = str(queue_id or "").strip()
    if not qid:
        return {
            "queue_id": "",
            "queue_exists": False,
            "enabled": True,
            "paused": False,
            "max_concurrency": None,
            "instance_active_concurrency": 0,
            "chain_active_concurrency": 0,
            "active_concurrency": 0,
            "available_concurrency": None,
            "can_dispatch": True,
            "reason": "",
        }
    qrow = conn.execute("SELECT * FROM task_queues WHERE id = ?", (qid,)).fetchone()
    if not qrow:
        return {
            "queue_id": qid,
            "queue_exists": False,
            "enabled": True,
            "paused": False,
            "max_concurrency": None,
            "instance_active_concurrency": 0,
            "chain_active_concurrency": 0,
            "active_concurrency": 0,
            "available_concurrency": None,
            "can_dispatch": True,
            "reason": "",
        }
    q = dict(qrow)
    enabled = int(q["enabled"]) if q.get("enabled") is not None else 1
    paused = int(q.get("paused") or 0)
    cap = parse_max_concurrency(q.get("max_concurrency"))

    placeholders = ",".join("?" * len(OCCUPYING_STATUSES))
    inst_row = conn.execute(
        f"SELECT COALESCE(SUM(CASE WHEN concurrent_num > 0 THEN concurrent_num ELSE 1 END), 0) AS c "
        f"FROM task_instances WHERE queue_id = ? AND status IN ({placeholders})",
        (qid, *OCCUPYING_STATUSES),
    ).fetchone()
    inst_active = int(inst_row["c"] or 0) if inst_row else 0

    chain_row = conn.execute(
        "SELECT COUNT(*) AS c FROM chain_case_stage_runs WHERE queue_id = ? AND status = 'running'",
        (qid,),
    ).fetchone()
    chain_active = int(chain_row["c"] or 0) if chain_row else 0
    total_active = inst_active + chain_active

    if not enabled:
        return {
            "queue_id": qid,
            "queue_exists": True,
            "enabled": False,
            "paused": bool(paused),
            "max_concurrency": cap,
            "instance_active_concurrency": inst_active,
            "chain_active_concurrency": chain_active,
            "active_concurrency": total_active,
            "available_concurrency": 0,
            "can_dispatch": False,
            "reason": f"队列 {qid} 已停用",
        }
    if paused:
        return {
            "queue_id": qid,
            "queue_exists": True,
            "enabled": True,
            "paused": True,
            "max_concurrency": cap,
            "instance_active_concurrency": inst_active,
            "chain_active_concurrency": chain_active,
            "active_concurrency": total_active,
            "available_concurrency": 0,
            "can_dispatch": False,
            "reason": f"队列 {qid} 已暂停",
        }
    if cap is None:
        return {
            "queue_id": qid,
            "queue_exists": True,
            "enabled": True,
            "paused": False,
            "max_concurrency": None,
            "instance_active_concurrency": inst_active,
            "chain_active_concurrency": chain_active,
            "active_concurrency": total_active,
            "available_concurrency": None,
            "can_dispatch": True,
            "reason": "",
        }
    avail = max(0, cap - total_active)
    can_dispatch = (total_active + 1) <= cap
    reason = "" if can_dispatch else f"队列 {qid} 并发配额已满 ({total_active}/{cap})"
    return {
        "queue_id": qid,
        "queue_exists": True,
        "enabled": True,
        "paused": False,
        "max_concurrency": cap,
        "instance_active_concurrency": inst_active,
        "chain_active_concurrency": chain_active,
        "active_concurrency": total_active,
        "available_concurrency": avail,
        "can_dispatch": can_dispatch,
        "reason": reason,
    }


def _queue_capacity_available(conn, queue_id: str) -> tuple[bool, str]:
    """Check HIVE ``task_queues`` enabled/paused and TEAM-245 soft-isolation ``max_concurrency``."""
    snap = get_queue_quota_snapshot(conn, queue_id)
    return bool(snap["can_dispatch"]), str(snap["reason"] or "")


def _load_batch_and_stages(conn, batch_id: str) -> tuple[Optional[dict], list[dict]]:
    brow = conn.execute("SELECT * FROM chain_batches WHERE id = ?", (batch_id,)).fetchone()
    if not brow:
        return None, []
    srows = conn.execute(
        "SELECT * FROM chain_stages WHERE batch_id = ? ORDER BY stage_index ASC",
        (batch_id,),
    ).fetchall()
    stages = []
    for r in srows:
        d = dict(r)
        d["batch_code_source"] = _json_loads(d.get("batch_code_source_json"), {})
        d["verifier_code_source"] = _json_loads(d.get("verifier_code_source_json"), {})
        d["model_slots"] = _json_loads(d.get("model_slots_json"), {})
        d["verifier_config"] = _json_loads(d.get("verifier_config_json"), {})
        d["stage_params"] = _json_loads(d.get("stage_params_json"), {})
        stages.append(d)
    return dict(brow), stages


def _latest_runs_for_case(conn, batch_id: str, case_id: str) -> dict[int, dict]:
    """Return ``{stage_index: latest_attempt_row}`` for a single case."""
    rows = conn.execute(
        "SELECT id, batch_id, case_id, stage_index, node_id, attempt, status, verdict "
        "FROM chain_case_stage_runs WHERE batch_id = ? AND case_id = ? "
        "ORDER BY stage_index ASC, attempt ASC, id ASC",
        (batch_id, case_id),
    ).fetchall()
    out: dict[int, dict] = {}
    for r in rows:
        d = dict(r)
        out[int(d["stage_index"])] = d
    return out


def _latest_runs_by_case(conn, batch_id: str) -> dict[str, dict[int, dict]]:
    """Return ``{case_id: {stage_index: latest_attempt_row}}``."""
    rows = conn.execute(
        "SELECT * FROM chain_case_stage_runs WHERE batch_id = ? "
        "ORDER BY case_id ASC, stage_index ASC, attempt ASC",
        (batch_id,),
    ).fetchall()
    out: dict[str, dict[int, dict]] = {}
    for r in rows:
        d = dict(r)
        out.setdefault(d["case_id"], {})[int(d["stage_index"])] = d
    return out


def _max_attempt_for(conn, batch_id: str, case_id: str, stage_index: int) -> int:
    row = conn.execute(
        "SELECT MAX(attempt) AS m FROM chain_case_stage_runs "
        "WHERE batch_id = ? AND case_id = ? AND stage_index = ?",
        (batch_id, case_id, stage_index),
    ).fetchone()
    return int(row["m"] or 0) if row else 0


def _ensure_stage_run_row(
    conn,
    *,
    batch: dict,
    stage: dict,
    case_id: str,
    attempt: int,
    status: str = "queued",
    upstream_obs_uri: str = "",
    continue_downstream: bool = True,
) -> int:
    stage_idx = int(stage["stage_index"])
    node_id = stage["node_id"]
    obs_uri = build_case_node_obs_uri(batch["obs_root"], case_id, node_id, attempt, sanitize=False)
    traj_uuid = derive_traj_uuid(batch["id"], case_id, node_id, attempt)
    now = _utc_now()
    cur = conn.execute(
        """INSERT INTO chain_case_stage_runs
           (batch_id, case_id, stage_index, node_id, attempt, execution_mode, status,
            queue_id, traj_uuid, obs_uri, upstream_obs_uri, continue_downstream, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            batch["id"],
            case_id,
            stage_idx,
            node_id,
            attempt,
            stage["execution_mode"],
            status,
            stage.get("queue_id") or "",
            traj_uuid,
            obs_uri,
            upstream_obs_uri,
            1 if continue_downstream else 0,
            now,
        ),
    )
    return int(cur.lastrowid)


def _short_circuit_downstream(
    conn,
    *,
    batch: dict,
    stages: list[dict],
    case_id: str,
    failed_stage_index: int,
    verdict: str,
    reason: str,
) -> None:
    """Immediately mark all downstream stages of ``case_id`` as ``skipped``."""
    now = _utc_now()
    for st in stages:
        sidx = int(st["stage_index"])
        if sidx <= failed_stage_index:
            continue
        # Only insert a skipped record for the next attempt if no queued/running row exists;
        # if a queued row already exists, mark it skipped.
        existing_pending = conn.execute(
            "SELECT id FROM chain_case_stage_runs "
            "WHERE batch_id = ? AND case_id = ? AND stage_index = ? AND status IN ('pending', 'queued') "
            "ORDER BY attempt DESC LIMIT 1",
            (batch["id"], case_id, sidx),
        ).fetchone()
        if existing_pending:
            conn.execute(
                "UPDATE chain_case_stage_runs SET status='skipped', verdict='', error_message=?, "
                "finished_at=?, updated_at=? WHERE id=?",
                (f"上游阶段 {failed_stage_index} 短路终止: {reason}", now, now, existing_pending["id"]),
            )
        else:
            next_att = _max_attempt_for(conn, batch["id"], case_id, sidx) + 1
            run_id = _ensure_stage_run_row(
                conn,
                batch=batch,
                stage=st,
                case_id=case_id,
                attempt=next_att,
                status="skipped",
                continue_downstream=True,
            )
            conn.execute(
                "UPDATE chain_case_stage_runs SET error_message=?, finished_at=?, updated_at=? WHERE id=?",
                (f"上游阶段 {failed_stage_index} 短路终止: {reason}", now, now, run_id),
            )

    case_status = "rejected" if verdict == "reject" else "failed"
    conn.execute(
        """UPDATE chain_cases
           SET status=?, final_verdict=?, current_stage_index=?,
               short_circuit_stage_index=?, short_circuit_reason=?,
               finished_at=?, updated_at=?
           WHERE batch_id=? AND case_id=?""",
        (
            case_status,
            verdict,
            failed_stage_index,
            failed_stage_index,
            sanitize_secret_text(reason)[:500],
            now,
            now,
            batch["id"],
            case_id,
        ),
    )


def _refresh_batch_terminal_status(conn, batch_id: str) -> str:
    """Recompute batch status once no queued/running work remains."""
    brow = conn.execute("SELECT status FROM chain_batches WHERE id = ?", (batch_id,)).fetchone()
    if not brow:
        return ""
    cur_status = brow["status"]
    if cur_status in ("paused", "cancelled"):
        return cur_status

    active_runs = conn.execute(
        "SELECT COUNT(*) AS c FROM chain_case_stage_runs WHERE batch_id = ? AND status IN ('pending', 'queued', 'running')",
        (batch_id,),
    ).fetchone()["c"]
    if int(active_runs or 0) > 0:
        return cur_status

    unfinished_cases = conn.execute(
        "SELECT COUNT(*) AS c FROM chain_cases WHERE batch_id = ? AND status IN ('pending', 'running')",
        (batch_id,),
    ).fetchone()["c"]
    if int(unfinished_cases or 0) > 0:
        return cur_status

    now = _utc_now()
    conn.execute(
        "UPDATE chain_batches SET status='completed', finished_at=?, updated_at=? WHERE id=? AND status='running'",
        (now, now, batch_id),
    )
    return "completed"


def _build_upstream_context(conn, batch_id: str, case_id: str, stage_index: int) -> tuple[dict[str, Any], str]:
    """Assemble PipelineSandbox-compatible upstream context from latest completed upstream stages."""
    if stage_index <= 0:
        return {"upstream": None, "all_upstreams": {}}, ""
    rows = conn.execute(
        "SELECT * FROM chain_case_stage_runs "
        "WHERE batch_id = ? AND case_id = ? AND stage_index < ? "
        "ORDER BY stage_index ASC, attempt ASC",
        (batch_id, case_id, stage_index),
    ).fetchall()
    latest: dict[int, dict] = {}
    for r in rows:
        d = dict(r)
        latest[int(d["stage_index"])] = d

    all_upstreams: dict[str, Any] = {}
    immediate_upstream: Optional[dict[str, Any]] = None
    immediate_obs_uri = ""
    for sidx in sorted(latest):
        rec = latest[sidx]
        receipt = _json_loads(rec.get("receipt_json"), {})
        item = {
            "stage_index": sidx,
            "node_id": rec["node_id"],
            "attempt": int(rec["attempt"]),
            "obs_uri": rec["obs_uri"],
            "receipt_uri": rec["obs_uri"].rstrip("/") + "/result.json",
            "traj_uuid": rec["traj_uuid"],
            "decision": rec["verdict"],
            "outputs": receipt.get("outputs") or {},
            "stages": receipt.get("stages") or {},
        }
        all_upstreams[rec["node_id"]] = item
        if sidx == stage_index - 1:
            immediate_upstream = item
            immediate_obs_uri = rec["obs_uri"]

    return {"upstream": immediate_upstream, "all_upstreams": all_upstreams}, immediate_obs_uri


def _claim_dispatchable_runs(batch_id: str) -> list[tuple[int, StageExecutionContext]]:
    """Atomically claim all queued stage runs permitted by stage ``max_concurrency`` & HIVE queue quotas."""
    claimed: list[tuple[int, StageExecutionContext]] = []
    with get_connection() as conn:
        batch, stages = _load_batch_and_stages(conn, batch_id)
        if not batch or batch["status"] != "running":
            return []
        stage_by_idx = {int(s["stage_index"]): s for s in stages}
        now = _utc_now()

        # First ensure any 'pending' cases have Stage 0 queued
        pending_cases = conn.execute(
            "SELECT case_id FROM chain_cases WHERE batch_id = ? AND status = 'pending' ORDER BY case_index ASC",
            (batch_id,),
        ).fetchall()
        if pending_cases and stages:
            s0 = stages[0]
            for pc in pending_cases:
                cid = pc["case_id"]
                existing = conn.execute(
                    "SELECT id FROM chain_case_stage_runs WHERE batch_id=? AND case_id=? AND stage_index=0",
                    (batch_id, cid),
                ).fetchone()
                if not existing:
                    _ensure_stage_run_row(conn, batch=batch, stage=s0, case_id=cid, attempt=1, status="queued")
                conn.execute(
                    "UPDATE chain_cases SET status='running', current_stage_index=0, started_at=COALESCE(started_at, ?), updated_at=? "
                    "WHERE batch_id=? AND case_id=? AND status='pending'",
                    (now, now, batch_id, cid),
                )

        # Current active counts per stage (computed first to avoid scanning full queued tables when full)
        active_by_stage: dict[int, int] = {}
        for r in conn.execute(
            "SELECT stage_index, COUNT(*) AS c FROM chain_case_stage_runs "
            "WHERE batch_id = ? AND status = 'running' GROUP BY stage_index",
            (batch_id,),
        ).fetchall():
            active_by_stage[int(r["stage_index"])] = int(r["c"] or 0)

        # Iterate stages in descending stage_index order (favors draining downstream WIP first),
        # querying at most the remaining open slots per stage via (batch_id, stage_index, status) index.
        for sidx in sorted(stage_by_idx.keys(), reverse=True):
            stage = stage_by_idx[sidx]
            stage_cap = max(1, int(stage.get("max_concurrency") or 1))
            remaining_slots = stage_cap - active_by_stage.get(sidx, 0)
            if remaining_slots <= 0:
                continue
            ok_q, _reason = _queue_capacity_available(conn, stage.get("queue_id") or "")
            if not ok_q:
                continue

            queued_rows = conn.execute(
                "SELECT id, case_id, stage_index, attempt, obs_uri, upstream_obs_uri, traj_uuid "
                "FROM chain_case_stage_runs WHERE batch_id = ? AND stage_index = ? AND status = 'queued' "
                "ORDER BY id ASC LIMIT ?",
                (batch_id, sidx, remaining_slots),
            ).fetchall()
            for qrow in queued_rows:
                run = dict(qrow)
                if active_by_stage.get(sidx, 0) >= stage_cap:
                    break
                ok_q, _reason = _queue_capacity_available(conn, stage.get("queue_id") or "")
                if not ok_q:
                    break

                # Atomically transition queued -> running (clear any stale sandbox_released flag from prior recovery)
                cur = conn.execute(
                    "UPDATE chain_case_stage_runs SET status='running', sandbox_released=0, "
                    "sandbox_released_at=NULL, started_at=?, updated_at=? "
                    "WHERE id=? AND status='queued'",
                    (now, now, run["id"]),
                )
                if cur.rowcount == 0:
                    continue
                active_by_stage[sidx] = active_by_stage.get(sidx, 0) + 1

                conn.execute(
                    "UPDATE chain_cases SET status='running', current_stage_index=?, started_at=COALESCE(started_at, ?), updated_at=? "
                    "WHERE batch_id=? AND case_id=?",
                    (sidx, now, now, batch_id, run["case_id"]),
                )

                case_row = conn.execute(
                    "SELECT input_spec_json FROM chain_cases WHERE batch_id=? AND case_id=?",
                    (batch_id, run["case_id"]),
                ).fetchone()
                input_spec = _json_loads(case_row["input_spec_json"] if case_row else "{}", {})
                upstream_ctx, upstream_obs_uri = _build_upstream_context(conn, batch_id, run["case_id"], sidx)
                if upstream_obs_uri and not run.get("upstream_obs_uri"):
                    conn.execute(
                        "UPDATE chain_case_stage_runs SET upstream_obs_uri=? WHERE id=?",
                        (upstream_obs_uri, run["id"]),
                    )

                ctx = StageExecutionContext(
                    batch_id=batch_id,
                    case_id=run["case_id"],
                    stage_index=sidx,
                    node_id=stage["node_id"],
                    attempt=int(run["attempt"]),
                    execution_mode=stage["execution_mode"],
                    harness_type=stage["harness_type"],
                    specialty=batch.get("specialty") or "general",
                    obs_root=batch["obs_root"],
                    stage_obs_uri=run["obs_uri"],
                    traj_uuid=run["traj_uuid"],
                    image_name=stage.get("image_name") or "",
                    sandbox_type=stage.get("sandbox_type") or "linux",
                    sandbox_config_id=stage.get("sandbox_config_id"),
                    code_repo_id=stage.get("code_repo_id"),
                    batch_code_source=stage["batch_code_source"],
                    verifier_code_source=stage["verifier_code_source"],
                    model_slots=stage["model_slots"],
                    queue_id=stage.get("queue_id") or "",
                    verifier_config=stage["verifier_config"],
                    stage_params=stage["stage_params"],
                    input_spec=input_spec,
                    upstream_context=upstream_ctx,
                    runner_mode=batch.get("runner_mode") or "auto",
                )
                claimed.append((int(run["id"]), ctx))
    return claimed


def _complete_stage_run(run_id: int, ctx: StageExecutionContext, res: StageExecutionResult) -> dict[str, bool]:
    """Persist stage outcome & sandbox release, then advance next stage OR short-circuit downstream."""
    now = _utc_now()
    verdict = res.verdict if res.verdict in ("pass", "reject", "error") else "error"
    final_status = verdict
    outcome = {"case_final_passed": False, "auto_streaming": False}

    with get_connection() as conn:
        batch, stages = _load_batch_and_stages(conn, ctx.batch_id)
        if not batch:
            return outcome
        outcome["auto_streaming"] = is_batch_auto_streaming_enabled(batch)
        run_row = conn.execute("SELECT * FROM chain_case_stage_runs WHERE id = ?", (run_id,)).fetchone()
        if not run_row:
            return outcome

        # 1. Record stage completion & explicit sandbox release FIRST
        conn.execute(
            """UPDATE chain_case_stage_runs
               SET status=?, verdict=?, sandbox_id=?, sandbox_released=?, sandbox_released_at=?,
                   receipt_json=?, logs_text=?, log_file_path=?, error_code=?, error_message=?,
                   finished_at=?, updated_at=?
               WHERE id=?""",
            (
                final_status,
                verdict,
                res.sandbox_id,
                1 if res.sandbox_released else 0,
                res.sandbox_released_at or now,
                json.dumps(res.receipt or {}, ensure_ascii=False),
                sanitize_secret_text(res.logs_text or "")[-16000:],
                res.log_file_path or "",
                res.error_code or "",
                sanitize_secret_text(res.error_message or "")[:1000],
                now,
                now,
                run_id,
            ),
        )

        # If batch was cancelled while this sandbox was finishing, don't enqueue downstream stages
        if batch["status"] == "cancelled":
            conn.execute(
                "UPDATE chain_cases SET status='cancelled', finished_at=?, updated_at=? "
                "WHERE batch_id=? AND case_id=? AND status IN ('pending', 'running')",
                (now, now, ctx.batch_id, ctx.case_id),
            )
            return outcome

        continue_downstream = bool(int(run_row["continue_downstream"] if run_row["continue_downstream"] is not None else 1))
        next_stage_idx = ctx.stage_index + 1

        # 2. Evaluate verdict -> advance next stage OR short-circuit immediately
        if verdict == "pass":
            if continue_downstream and next_stage_idx < len(stages):
                next_stage = stages[next_stage_idx]
                next_attempt = _max_attempt_for(conn, ctx.batch_id, ctx.case_id, next_stage_idx) + 1
                _ensure_stage_run_row(
                    conn,
                    batch=batch,
                    stage=next_stage,
                    case_id=ctx.case_id,
                    attempt=next_attempt,
                    status="queued",
                    upstream_obs_uri=res.obs_uri,
                    continue_downstream=True,
                )
                conn.execute(
                    "UPDATE chain_cases SET current_stage_index=?, status='running', "
                    "short_circuit_stage_index=NULL, short_circuit_reason='', updated_at=? "
                    "WHERE batch_id=? AND case_id=?",
                    (next_stage_idx, now, ctx.batch_id, ctx.case_id),
                )
            else:
                # Reached end of chain (or single-stage targeted rerun without downstream)
                # Compute overall case verdict from latest stage runs across all stages
                all_latest = _latest_runs_for_case(conn, ctx.batch_id, ctx.case_id)
                all_passed = bool(stages) and all(
                    (all_latest.get(i, {}).get("verdict") == "pass") for i in range(len(stages))
                )
                if next_stage_idx >= len(stages) or all_passed:
                    conn.execute(
                        "UPDATE chain_cases SET status='completed', final_verdict='pass', "
                        "current_stage_index=?, short_circuit_stage_index=NULL, short_circuit_reason='', "
                        "finished_at=?, updated_at=? WHERE batch_id=? AND case_id=?",
                        (ctx.stage_index, now, now, ctx.batch_id, ctx.case_id),
                    )
                    if all_passed:
                        outcome["case_final_passed"] = True
                else:
                    # Targeted rerun passed without continue_downstream; leave case completed/synced
                    conn.execute(
                        "UPDATE chain_cases SET status='completed', final_verdict='pass', "
                        "current_stage_index=?, finished_at=?, updated_at=? WHERE batch_id=? AND case_id=?",
                        (ctx.stage_index, now, now, ctx.batch_id, ctx.case_id),
                    )
        else:
            # FAIL-FAST SHORT-CIRCUIT: preserve upstream artifacts, mark all downstream stages skipped
            reason = res.error_message or res.error_code or f"verifier verdict={verdict}"
            _short_circuit_downstream(
                conn,
                batch=batch,
                stages=stages,
                case_id=ctx.case_id,
                failed_stage_index=ctx.stage_index,
                verdict=verdict,
                reason=reason,
            )

        if not outcome["auto_streaming"]:
            _refresh_batch_terminal_status(conn, ctx.batch_id)

    return outcome


def _update_stage_run_live_progress(run_id: int, update: Mapping[str, Any]) -> None:
    """Persist live sandbox_id and rolling incremental logs while a stage run is still running (TEAM-294)."""
    if not isinstance(update, Mapping):
        return
    sbx_id = str(update.get("sandbox_id") or "").strip()
    raw_logs = update.get("logs_text")
    has_logs = raw_logs is not None
    safe_logs = sanitize_secret_text(str(raw_logs or ""))[-32000:] if has_logs else None
    if not sbx_id and not has_logs:
        return
    now = _utc_now()
    try:
        with get_connection() as conn:
            if sbx_id and has_logs:
                conn.execute(
                    "UPDATE chain_case_stage_runs "
                    "SET sandbox_id=?, logs_text=?, updated_at=? "
                    "WHERE id=? AND status='running'",
                    (sbx_id, safe_logs, now, run_id),
                )
            elif sbx_id:
                conn.execute(
                    "UPDATE chain_case_stage_runs "
                    "SET sandbox_id=?, updated_at=? "
                    "WHERE id=? AND status='running'",
                    (sbx_id, now, run_id),
                )
            elif has_logs:
                conn.execute(
                    "UPDATE chain_case_stage_runs "
                    "SET logs_text=?, updated_at=? "
                    "WHERE id=? AND status='running'",
                    (safe_logs, now, run_id),
                )
    except Exception:
        logger.debug("live progress update skipped for run_id=%s", run_id, exc_info=True)


async def _run_single_stage_task(run_id: int, ctx: StageExecutionContext) -> None:
    runner = get_stage_runner()
    if ctx.progress_callback is None:
        ctx.progress_callback = lambda upd, _rid=run_id: _update_stage_run_live_progress(_rid, upd)
    try:
        res = await runner(ctx)
    except asyncio.CancelledError:
        now = _utc_now()
        with get_connection() as conn:
            conn.execute(
                "UPDATE chain_case_stage_runs SET status='cancelled', sandbox_released=1, "
                "sandbox_released_at=?, finished_at=?, updated_at=? WHERE id=? AND status='running'",
                (now, now, now, run_id),
            )
        _wake_all_active_batches()
        raise
    except Exception as exc:
        now = _utc_now()
        res = StageExecutionResult(
            sandbox_id=f"sbx-err-{run_id}",
            sandbox_released=True,
            sandbox_released_at=now,
            status="error",
            verdict="error",
            obs_uri=ctx.stage_obs_uri,
            traj_uuid=ctx.traj_uuid,
            error_code=type(exc).__name__,
            error_message=sanitize_secret_text(str(exc)),
        )
    outcome = _complete_stage_run(run_id, ctx, res)
    if outcome.get("case_final_passed") and outcome.get("auto_streaming"):
        await asyncio.to_thread(maybe_auto_archive_on_case_pass, ctx.batch_id, ctx.case_id)
    _wake_batch(ctx.batch_id)


async def _batch_driver_loop(batch_id: str) -> None:
    """Event-driven per-case streaming scheduler loop for one chain batch."""
    wakeup = asyncio.Event()
    in_flight: set[asyncio.Task] = set()
    with _SCHED_LOOP_LOCK:
        _BATCH_WAKEUPS[batch_id] = wakeup
        _BATCH_IN_FLIGHT[batch_id] = in_flight
    try:
        while True:
            with _SCHED_LOOP_LOCK:
                _BATCH_RESCAN.discard(batch_id)
            wakeup.clear()
            claimed = _claim_dispatchable_runs(batch_id)
            for run_id, ctx in claimed:
                t = asyncio.create_task(_run_single_stage_task(run_id, ctx))
                in_flight.add(t)
                t.add_done_callback(in_flight.discard)

            needs_terminal_flush = False
            with get_connection() as conn:
                brow = conn.execute("SELECT status, archive_config_json FROM chain_batches WHERE id = ?", (batch_id,)).fetchone()
                bstatus = brow["status"] if brow else "deleted"
                rem_queued = conn.execute(
                    "SELECT COUNT(*) AS c FROM chain_case_stage_runs WHERE batch_id = ? AND status IN ('pending', 'queued', 'running')",
                    (batch_id,),
                ).fetchone()["c"]
                if bstatus == "running" and int(rem_queued or 0) == 0 and not in_flight:
                    needs_terminal_flush = bool(brow and is_batch_auto_streaming_enabled(dict(brow)))
                    if not needs_terminal_flush:
                        bstatus = _refresh_batch_terminal_status(conn, batch_id)

            # Immediately cancel in-flight sandboxes when batch is cancelled/deleted so cluster
            # sandboxes and shared queue concurrency slots are released instead of leaking until TTL.
            if bstatus in ("cancelled", "deleted") and in_flight:
                pending_cancel = [t for t in list(in_flight) if not t.done()]
                for t in pending_cancel:
                    t.cancel()
                if pending_cancel:
                    await asyncio.gather(*pending_cancel, return_exceptions=True)
                _wake_all_active_batches()

            if needs_terminal_flush:
                await asyncio.to_thread(maybe_auto_flush_on_batch_terminal, batch_id)
                with get_connection() as conn:
                    bstatus = _refresh_batch_terminal_status(conn, batch_id)

            if bstatus in ("completed", "failed", "cancelled", "deleted", "paused") and not in_flight:
                should_exit = False
                with _SCHED_LOOP_LOCK:
                    if batch_id in _BATCH_RESCAN:
                        _BATCH_RESCAN.discard(batch_id)
                    else:
                        if _BATCH_WAKEUPS.get(batch_id) is wakeup:
                            _BATCH_TASKS.pop(batch_id, None)
                            _BATCH_WAKEUPS.pop(batch_id, None)
                            _BATCH_IN_FLIGHT.pop(batch_id, None)
                        should_exit = True
                if should_exit:
                    if bstatus in ("completed", "failed", "cancelled", "deleted"):
                        clear_batch_model_key_cache(batch_id)
                    break
                continue

            # Wait for next completion / queue release / wakeup (short poll fallback for external HIVE queue changes)
            try:
                await asyncio.wait_for(wakeup.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                pass
    finally:
        if in_flight:
            await asyncio.gather(*list(in_flight), return_exceptions=True)
        with _SCHED_LOOP_LOCK:
            if _BATCH_WAKEUPS.get(batch_id) is wakeup:
                _BATCH_TASKS.pop(batch_id, None)
                _BATCH_WAKEUPS.pop(batch_id, None)
                _BATCH_IN_FLIGHT.pop(batch_id, None)


def ensure_batch_driver_running(batch_id: str) -> ConcurrentFuture:
    """Ensure the per-batch streaming scheduler loop is running on the dedicated scheduler loop."""
    with _SCHED_LOOP_LOCK:
        _BATCH_RESCAN.add(batch_id)
        existing = _BATCH_TASKS.get(batch_id)
        if existing is not None and not existing.done():
            _wake_batch(batch_id)
            return existing
        loop = _get_scheduler_loop_locked()
        fut = asyncio.run_coroutine_threadsafe(_batch_driver_loop(batch_id), loop)
        _BATCH_TASKS[batch_id] = fut
        return fut


def wait_for_all_drivers(timeout: float = 5.0) -> None:
    """Block briefly until active scheduler futures finish (useful in test teardown)."""
    with _SCHED_LOOP_LOCK:
        futs = list(_BATCH_TASKS.values())
    for fut in futs:
        if not fut.done():
            try:
                fut.result(timeout=timeout)
            except Exception:
                pass


async def wait_for_batch(batch_id: str, *, timeout: float = 30.0) -> str:
    """Await completion of an active batch driver (helper for tests and synchronous scripts)."""
    fut = _BATCH_TASKS.get(batch_id)
    if fut is not None:
        await asyncio.wait_for(asyncio.wrap_future(fut), timeout=timeout)
    with get_connection() as conn:
        row = conn.execute("SELECT status FROM chain_batches WHERE id = ?", (batch_id,)).fetchone()
        return row["status"] if row else "deleted"


async def start_chain_batch(batch_id: str) -> dict[str, Any]:
    now = _utc_now()
    with get_connection() as conn:
        batch, stages = _load_batch_and_stages(conn, batch_id)
        if not batch:
            raise KeyError("链式批次不存在")
        if batch["status"] in ("cancelled",):
            raise ChainValidationError("已取消的批次不可直接启动，请使用补跑或新建批次")
        if batch["status"] == "completed":
            return batch
        conn.execute(
            "UPDATE chain_batches SET status='running', started_at=COALESCE(started_at, ?), "
            "finished_at=NULL, updated_at=? WHERE id=?",
            (now, now, batch_id),
        )
        batch["status"] = "running"
    ensure_batch_driver_running(batch_id)
    return batch


async def pause_chain_batch(batch_id: str) -> dict[str, Any]:
    now = _utc_now()
    with get_connection() as conn:
        batch, _ = _load_batch_and_stages(conn, batch_id)
        if not batch:
            raise KeyError("链式批次不存在")
        if batch["status"] != "running":
            raise ChainValidationError(f"当前状态 {batch['status']} 不可暂停")
        conn.execute(
            "UPDATE chain_batches SET status='paused', updated_at=? WHERE id=?",
            (now, batch_id),
        )
        batch["status"] = "paused"
    _wake_batch(batch_id)
    return batch


async def cancel_chain_batch(batch_id: str) -> dict[str, Any]:
    now = _utc_now()
    with _SCHED_LOOP_LOCK:
        driver_fut = _BATCH_TASKS.get(batch_id)
        has_live_driver = driver_fut is not None and not driver_fut.done()
        live_tasks = [t for t in (_BATCH_IN_FLIGHT.get(batch_id) or ()) if not t.done()]
        loop = _SCHED_LOOP

    with get_connection() as conn:
        batch, _ = _load_batch_and_stages(conn, batch_id)
        if not batch:
            raise KeyError("链式批次不存在")
        conn.execute(
            "UPDATE chain_batches SET status='cancelled', finished_at=?, updated_at=? WHERE id=?",
            (now, now, batch_id),
        )
        conn.execute(
            "UPDATE chain_case_stage_runs SET status='cancelled', finished_at=?, updated_at=? "
            "WHERE batch_id=? AND status IN ('pending', 'queued')",
            (now, now, batch_id),
        )
        # If no live driver/task owns in-flight runs (e.g. orphaned rows), release them directly
        # so cancelled batches cannot permanently occupy shared queue concurrency slots.
        if not has_live_driver and not live_tasks:
            conn.execute(
                "UPDATE chain_case_stage_runs SET status='cancelled', sandbox_released=1, "
                "sandbox_released_at=COALESCE(sandbox_released_at, ?), finished_at=?, updated_at=? "
                "WHERE batch_id=? AND status='running'",
                (now, now, now, batch_id),
            )
        conn.execute(
            "UPDATE chain_cases SET status='cancelled', finished_at=?, updated_at=? "
            "WHERE batch_id=? AND status IN ('pending', 'running')",
            (now, now, batch_id),
        )
        batch["status"] = "cancelled"

    if live_tasks and loop is not None and loop.is_running():
        for t in live_tasks:
            loop.call_soon_threadsafe(t.cancel)

    clear_batch_model_key_cache(batch_id)
    _wake_batch(batch_id)
    _wake_all_active_batches()
    return batch


async def rerun_chain_batch(
    batch_id: str,
    *,
    case_ids: Sequence[str] = (),
    stage_index: Optional[int] = None,
    node_id: Optional[str] = None,
    only_failed_or_rejected: bool = False,
    continue_downstream: bool = True,
    allow_without_upstream_pass: bool = False,
) -> dict[str, Any]:
    """Targeted per-case and/or per-stage rerun with attempt auto-increment & downstream streaming."""
    now = _utc_now()
    scheduled: list[dict[str, Any]] = []

    with get_connection() as conn:
        batch, stages = _load_batch_and_stages(conn, batch_id)
        if not batch:
            raise KeyError("链式批次不存在")
        if not stages:
            raise ChainValidationError("批次未配置任何阶段")

        # Resolve target stage_index if node_id specified
        target_stage_idx = stage_index
        if node_id:
            matched = [s for s in stages if s["node_id"] == node_id.strip()]
            if not matched:
                raise ChainValidationError(f"阶段 node_id={node_id!r} 不存在")
            target_stage_idx = int(matched[0]["stage_index"])
        if target_stage_idx is not None:
            if target_stage_idx < 0 or target_stage_idx >= len(stages):
                raise ChainValidationError(f"阶段索引越界: {target_stage_idx} (有效范围 0..{len(stages) - 1})")

        all_cases = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM chain_cases WHERE batch_id = ? ORDER BY case_index ASC",
                (batch_id,),
            ).fetchall()
        ]
        case_map = {c["case_id"]: c for c in all_cases}

        if case_ids:
            missing = [cid for cid in case_ids if cid not in case_map]
            if missing:
                raise ChainValidationError(f"以下单题不存在于当前批次: {missing}")
            selected_cases = [case_map[cid] for cid in dict.fromkeys(case_ids)]
        else:
            selected_cases = list(all_cases)

        latest_map = _latest_runs_by_case(conn, batch_id)

        for case in selected_cases:
            cid = case["case_id"]
            case_runs = latest_map.get(cid, {})

            # Determine effective stage index for this case
            if target_stage_idx is not None:
                eff_idx = target_stage_idx
            else:
                # Default to short_circuit_stage_index if set, else first non-pass stage, else 0
                if case.get("short_circuit_stage_index") is not None:
                    eff_idx = int(case["short_circuit_stage_index"])
                else:
                    eff_idx = 0
                    for i in range(len(stages)):
                        rec = case_runs.get(i)
                        if not rec or rec.get("verdict") != "pass":
                            eff_idx = i
                            break

            if only_failed_or_rejected:
                cur_rec = case_runs.get(eff_idx)
                cur_st = (cur_rec or {}).get("status") or ""
                if cur_st not in ("reject", "error", "failed", "skipped", "cancelled"):
                    continue

            # Guard: don't duplicate if already running/queued at this stage
            cur_rec = case_runs.get(eff_idx)
            if cur_rec and cur_rec.get("status") in ("running", "queued"):
                continue

            # Upstream pass check when rerunning stage > 0
            upstream_obs_uri = ""
            if eff_idx > 0:
                prev_rec = case_runs.get(eff_idx - 1)
                if not prev_rec or prev_rec.get("verdict") != "pass":
                    if not allow_without_upstream_pass:
                        raise ChainValidationError(
                            f"单题 {cid} 无法从阶段 {eff_idx} ({stages[eff_idx]['node_id']}) 定点补跑："
                            f"其上游阶段 {eff_idx - 1} ({stages[eff_idx - 1]['node_id']}) 尚未通过（pass）"
                        )
                else:
                    upstream_obs_uri = prev_rec.get("obs_uri") or ""

            stage = stages[eff_idx]
            next_attempt = _max_attempt_for(conn, batch_id, cid, eff_idx) + 1
            run_id = _ensure_stage_run_row(
                conn,
                batch=batch,
                stage=stage,
                case_id=cid,
                attempt=next_attempt,
                status="queued",
                upstream_obs_uri=upstream_obs_uri,
                continue_downstream=continue_downstream,
            )
            conn.execute(
                """UPDATE chain_cases
                   SET status='running', current_stage_index=?,
                       short_circuit_stage_index=NULL, short_circuit_reason='',
                       finished_at=NULL, updated_at=?
                   WHERE batch_id=? AND case_id=?""",
                (eff_idx, now, batch_id, cid),
            )
            scheduled.append({
                "run_id": run_id,
                "case_id": cid,
                "stage_index": eff_idx,
                "node_id": stage["node_id"],
                "attempt": next_attempt,
                "obs_uri": build_case_node_obs_uri(batch["obs_root"], cid, stage["node_id"], next_attempt, sanitize=False),
                "continue_downstream": continue_downstream,
            })

        if not scheduled:
            raise ChainValidationError("没有符合定点补跑条件的单题/阶段")

        conn.execute(
            "UPDATE chain_batches SET status='running', finished_at=NULL, updated_at=? WHERE id=?",
            (now, batch_id),
        )

    ensure_batch_driver_running(batch_id)
    return {
        "batch_id": batch_id,
        "scheduled_count": len(scheduled),
        "scheduled": scheduled,
    }


def compute_batch_funnel(conn, batch_id: str) -> list[dict[str, Any]]:
    """Compute per-stage funnel statistics using each case's latest attempt at each stage."""
    batch, stages = _load_batch_and_stages(conn, batch_id)
    if not batch:
        return []
    total_cases = int(batch.get("total_cases") or 0)

    # Aggregate latest attempt per (case_id, stage_index) directly in SQL without loading
    # logs_text / receipt_json into Python (critical for 10k-100k case batches).
    agg_rows = conn.execute(
        """SELECT stage_index, status, COUNT(*) AS cnt
           FROM (
               SELECT stage_index, status,
                      ROW_NUMBER() OVER (
                          PARTITION BY case_id, stage_index
                          ORDER BY attempt DESC, id DESC
                      ) AS rn
               FROM chain_case_stage_runs
               WHERE batch_id = ?
           )
           WHERE rn = 1
           GROUP BY stage_index, status""",
        (batch_id,),
    ).fetchall()
    stage_status_counts: dict[int, dict[str, int]] = {}
    for r in agg_rows:
        sidx = int(r["stage_index"])
        st_key = str(r["status"] or "pending")
        cnt = int(r["cnt"] or 0)
        bucket = stage_status_counts.setdefault(sidx, {})
        bucket[st_key] = bucket.get(st_key, 0) + cnt

    funnel: list[dict[str, Any]] = []
    quota_cache: dict[str, dict[str, Any]] = {}
    for st in stages:
        sidx = int(st["stage_index"])
        counts = {
            "pending": 0,
            "queued": 0,
            "running": 0,
            "pass": 0,
            "reject": 0,
            "error": 0,
            "skipped": 0,
            "cancelled": 0,
        }
        accounted = 0
        for st_key, cnt in stage_status_counts.get(sidx, {}).items():
            accounted += cnt
            if st_key in counts:
                counts[st_key] += cnt
            else:
                counts["error"] += cnt
        # Account for cases that have not created any run row for this stage yet
        missing_cases = max(0, total_cases - accounted)
        counts["pending"] += missing_cases

        completed_denom = counts["pass"] + counts["reject"] + counts["error"]
        pass_rate = round((counts["pass"] / completed_denom) * 100.0, 2) if completed_denom > 0 else 0.0

        stage_cap = max(1, int(st.get("max_concurrency") or 1))
        qid = str(st.get("queue_id") or "").strip()
        if qid not in quota_cache:
            quota_cache[qid] = get_queue_quota_snapshot(conn, qid)
        qsnap = quota_cache[qid]
        q_cap = qsnap["max_concurrency"]
        q_active = int(qsnap["active_concurrency"] or 0)
        q_avail = qsnap["available_concurrency"]
        q_disabled_or_paused = bool(qid and qsnap["queue_exists"] and (not qsnap["enabled"] or qsnap["paused"]))
        if q_disabled_or_paused:
            eff_cap = 0
        elif q_cap is not None:
            eff_cap = min(stage_cap, q_cap)
        else:
            eff_cap = stage_cap
        queue_capped = bool(q_disabled_or_paused or (q_cap is not None and stage_cap > q_cap))
        has_backlog = (counts["queued"] + counts["pending"]) > 0
        queue_throttled = bool(
            batch.get("status") == "running"
            and has_backlog
            and qid
            and (q_disabled_or_paused or (q_cap is not None and (q_avail or 0) <= 0))
        )
        throttle_reason = ""
        if q_disabled_or_paused:
            throttle_reason = str(qsnap["reason"] or f"队列 {qid} 不可调度")
        elif queue_capped:
            throttle_reason = (
                f"阶段并发配置 {stage_cap} 受队列 {qid} 软隔离配额上限 {q_cap} 约束"
                f"（当前队列已占 {q_active}/{q_cap}）"
            )
        elif queue_throttled and q_cap is not None:
            throttle_reason = f"队列 {qid} 并发配额已满 ({q_active}/{q_cap})"

        funnel.append({
            "stage_index": sidx,
            "node_id": st["node_id"],
            "name": st["name"],
            "execution_mode": st["execution_mode"],
            "harness_type": st["harness_type"],
            "queue_id": qid,
            "max_concurrency": stage_cap,
            "queue_max_concurrency": q_cap,
            "queue_active_concurrency": q_active,
            "queue_available_concurrency": q_avail,
            "effective_max_concurrency": eff_cap,
            "queue_capped": queue_capped,
            "queue_throttled": queue_throttled,
            "queue_throttle_reason": throttle_reason,
            "image_name": st.get("image_name") or "",
            "total": total_cases,
            "pending": counts["pending"],
            "queued": counts["queued"],
            "running": counts["running"],
            "pass_count": counts["pass"],
            "reject_count": counts["reject"],
            "error_count": counts["error"],
            "skipped_count": counts["skipped"],
            "cancelled_count": counts["cancelled"],
            "active_sandboxes": counts["running"],
            "pass_rate": pass_rate,
        })
    return funnel


def recover_orphan_running() -> int:
    """Startup hook: safely recover chain stage runs left ``running`` after an abrupt restart.

    Orphan ``running`` runs belonging to already-``cancelled`` batches are finalized as
    ``cancelled`` (never re-queued) so they cannot leak queue concurrency slots after restart.
    """
    now = _utc_now()
    recovered = 0
    with get_connection() as conn:
        rows = conn.execute(
            """SELECT r.id, r.batch_id, b.status AS batch_status
               FROM chain_case_stage_runs r
               LEFT JOIN chain_batches b ON b.id = r.batch_id
               WHERE r.status = 'running'"""
        ).fetchall()
        for r in rows:
            bstatus = str(r["batch_status"] or "").strip().lower()
            if bstatus == "cancelled":
                conn.execute(
                    "UPDATE chain_case_stage_runs SET status='cancelled', sandbox_released=1, "
                    "sandbox_released_at=?, finished_at=?, updated_at=? WHERE id=? AND status='running'",
                    (now, now, now, r["id"]),
                )
            else:
                conn.execute(
                    "UPDATE chain_case_stage_runs SET status='queued', sandbox_released=1, "
                    "sandbox_released_at=?, updated_at=? WHERE id=? AND status='running'",
                    (now, now, r["id"]),
                )
            recovered += 1
    return recovered


def resume_running_batches() -> int:
    """Startup hook: re-attach streaming scheduler drivers for all ``running`` chain batches."""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id FROM chain_batches WHERE status = 'running' ORDER BY seq ASC"
        ).fetchall()
    resumed = 0
    for r in rows:
        ensure_batch_driver_running(str(r["id"]))
        resumed += 1
    return resumed


def serialize_stage_run(row: Mapping[str, Any]) -> dict[str, Any]:
    obs_uri = str(row.get("obs_uri") or "")
    return {
        "id": int(row["id"]),
        "batch_id": row["batch_id"],
        "case_id": row["case_id"],
        "stage_index": int(row["stage_index"]),
        "node_id": row["node_id"],
        "attempt": int(row["attempt"]),
        "execution_mode": row["execution_mode"],
        "status": row["status"],
        "verdict": row.get("verdict") or "",
        "sandbox_id": row.get("sandbox_id") or "",
        "sandbox_released": bool(row.get("sandbox_released")),
        "sandbox_released_at": row.get("sandbox_released_at"),
        "queue_id": row.get("queue_id") or "",
        "traj_uuid": row.get("traj_uuid") or "",
        "obs_uri": obs_uri,
        "obs_browser_url": build_obs_browser_url(obs_uri, directory=True),
        "upstream_obs_uri": row.get("upstream_obs_uri") or "",
        "receipt": _json_loads(row.get("receipt_json"), {}),
        "error_code": row.get("error_code") or "",
        "error_message": row.get("error_message") or "",
        "started_at": row.get("started_at"),
        "finished_at": row.get("finished_at"),
        "updated_at": row.get("updated_at"),
    }
