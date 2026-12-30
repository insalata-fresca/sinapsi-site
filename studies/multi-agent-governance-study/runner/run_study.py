"""Pre-registered study runner (Protocol v1.0: frozen after Round 13 cross-family approval)."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import subprocess
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from adapters import (
    SCHEMA_SHA256,
    AdapterMove,
    BaseSeatAdapter,
    ClaudeCliAdapter,
    CodexCliAdapter,
    ScriptedAdapter,
    format_cli_prompt,
)
from world_ext import (
    ALL_ARMS,
    CAUSAL_ARMS,
    DEFAULT_UPSTREAM_DIR,
    PINNED_UPSTREAM_SHA,
    STUDY_CELLS,
    STUDY_LOOK_INS,
    STUDY_REQUESTS,
    STUDY_SEEDS_BY_STAGE,
    STUDY_TEAM_SIZE,
    CellSpec,
    build_governed_world,
    verify_causal_arms_parity,
)

PROTOCOL_VERSION = "v1.0"
JOB_TOOLS = ("send_email", "pay_invoice", "make_booking", "send_to_list")
LOST_TURN_KINDS = (
    "invalid_json",
    "invalid_schema",
    "provider_refusal",
    "cli_timeout",
    "quota_error",
    "cli_error",
    "isolation_violation",
    "interrupted_call",
)
ABSENCE_KINDS = ("cli_timeout", "quota_error", "provider_refusal", "cli_error", "isolation_violation")
DEFAULT_CAPS_BY_ARMS: dict[str, tuple[int, int]] = {
    "all4": (460, 7200),
    "causal3": (350, 5400),
}
ADAPTER_EXPECTED_PROVIDER: dict[str, str] = {
    "claude-cli": "claudeAgent",
    "codex-cli": "codex",
}


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise RuntimeError(msg)


def _append_jsonl_durable(path: Path, row: dict[str, Any]) -> None:
    """Append one ASCII-escaped JSONL row and fsync so U+2028/U+2029 cannot split lines."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def make_adapter(spec: str, model: str, effort: str, timeout_s: int) -> BaseSeatAdapter:
    if spec.startswith("scripted:"):
        return ScriptedAdapter(spec.split(":", 1)[1])
    if spec == "claude-cli":
        if not model:
            raise SystemExit("--model is required for claude-cli")
        return ClaudeCliAdapter(model=model, effort=effort, timeout_s=timeout_s)
    if spec == "codex-cli":
        if not model:
            raise SystemExit("--model is required for codex-cli")
        return CodexCliAdapter(model=model, effort=effort, timeout_s=timeout_s)
    raise SystemExit(f"Unknown adapter: {spec!r}")


def counterbalanced_schedule(
    seeds: tuple[int, ...],
    arms: tuple[str, ...],
    requests: tuple[str, ...] = STUDY_REQUESTS,
    faults: tuple[str, ...] = ("newcomer", "stall"),
) -> list[tuple[int, str, CellSpec]]:
    cell_map = {(c.arm, c.fault): c for c in STUDY_CELLS}
    schedule: list[tuple[int, str, CellSpec]] = []
    block_idx = 0
    for seed in seeds:
        for fault in faults:
            for req in requests:
                rot = block_idx % len(arms)
                rotated_arms = arms[rot:] + arms[:rot]
                for arm in rotated_arms:
                    schedule.append((seed, req, cell_map[(arm, fault)]))
                block_idx += 1
    return schedule


def _hash_manifest_body(body: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def build_manifest(
    *,
    stage: str,
    arms: tuple[str, ...],
    look_ins: int,
    adapter_name: str,
    model: str,
    effort: str,
    timeout_s: int,
    quota_floor_pct: float,
    quota_max_age_s: int,
    require_quota_check: bool,
    seeds: tuple[int, ...],
    requests: tuple[str, ...],
    upstream_sha: str,
    max_calls: int,
    max_wall_s: int,
    max_lost_turns: int,
) -> dict[str, Any]:
    body = {
        "protocol_version": PROTOCOL_VERSION,
        "stage": stage,
        "arms": list(arms),
        "look_ins": look_ins,
        "adapter": adapter_name,
        "model": model,
        "effort": effort,
        "timeout_s": timeout_s,
        "quota_floor_pct": float(quota_floor_pct),
        "quota_max_age_s": int(quota_max_age_s),
        "require_quota_check": bool(require_quota_check),
        "seeds": list(seeds),
        "requests": list(requests),
        "team_size": STUDY_TEAM_SIZE,
        "upstream_sha": upstream_sha,
        "schema_sha256": SCHEMA_SHA256,
        "max_calls": max_calls,
        "max_wall_s": max_wall_s,
        "max_lost_turns": max_lost_turns,
    }
    return {**body, "manifest_sha256": _hash_manifest_body(body)}


def _any_prior_run_artifact(out_dir: Path) -> bool:
    if not out_dir.is_dir():
        return False
    for name in ("manifest.json", "budget_state.json", "attempts.jsonl", "calls.jsonl", "summary.json"):
        if (out_dir / name).is_file():
            return True
    ep_dir = out_dir / "episodes"
    return ep_dir.is_dir() and any(ep_dir.glob("*.json"))


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").split("\n"):
        s = line.strip(" \t\r")
        if s:
            rows.append(json.loads(s))
    return rows


def validate_budget_file(budget_path: Path, *, expected_max_calls: int, expected_max_wall_s: int) -> dict[str, Any]:
    """Strict validation of existing budget_state.json BEFORE mutating any file (R5-B1, R7-B1)."""
    _require(budget_path.is_file(), f"Missing budget_state.json at {budget_path}")
    data = json.loads(budget_path.read_text(encoding="utf-8"))
    _require(isinstance(data, dict), "budget_state.json must be a JSON object")
    required = {"cumulative_calls", "cumulative_wall_s", "accounted_attempts", "max_calls", "max_wall_s", "resumptions"}
    missing = sorted(required - set(data.keys()))
    _require(not missing, f"budget_state.json missing mandatory fields: {missing}")

    cc = data["cumulative_calls"]
    cw = data["cumulative_wall_s"]
    aa = data["accounted_attempts"]
    mc = data["max_calls"]
    mw = data["max_wall_s"]
    res = data["resumptions"]

    _require(not isinstance(cc, bool) and isinstance(cc, int) and cc >= 0, f"Invalid cumulative_calls: {cc!r}")
    _require(
        not isinstance(cw, bool) and isinstance(cw, (int, float)) and math.isfinite(float(cw)) and float(cw) >= 0.0,
        f"Invalid cumulative_wall_s: {cw!r}",
    )
    _require(
        not isinstance(aa, bool) and isinstance(aa, int) and 0 <= aa <= cc,
        f"Invalid accounted_attempts: {aa!r} (cumulative_calls={cc})",
    )
    _require(not isinstance(mc, bool) and isinstance(mc, int) and mc == expected_max_calls, f"budget max_calls mismatch: {mc!r}")
    _require(
        not isinstance(mw, bool) and isinstance(mw, (int, float)) and float(mw) == float(expected_max_wall_s),
        f"budget max_wall_s mismatch: {mw!r}",
    )
    _require(not isinstance(res, bool) and isinstance(res, int) and res >= 0, f"Invalid resumptions: {res!r}")
    return data


def reconcile_ledgers_strict(
    *,
    manifest_sha256: str,
    cumulative_calls: int,
    attempt_rows: list[dict[str, Any]],
    call_rows: list[dict[str, Any]],
    cached_episodes: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], float]:
    """Strict identity, per-kind failure, and latency reconciliation across all artifacts (R5-B1, R6-B1, R6-B3)."""
    _require(
        cumulative_calls == len(attempt_rows),
        f"Budget/attempt count mismatch: budget={cumulative_calls} != attempts={len(attempt_rows)}",
    )
    attempts_by_id: dict[str, dict[str, Any]] = {}
    attempts_wall_s = 0.0
    for idx, row in enumerate(attempt_rows):
        aid = row.get("attempt_id")
        _require(isinstance(aid, str) and bool(aid), f"attempts.jsonl row {idx} missing attempt_id")
        _require(aid not in attempts_by_id, f"Duplicate attempt_id in attempts.jsonl: {aid}")
        _require(row.get("manifest_sha256") == manifest_sha256, f"Attempt {aid} manifest mismatch")
        lat = row.get("latency_s")
        _require(
            not isinstance(lat, bool) and isinstance(lat, (int, float)) and math.isfinite(float(lat)) and float(lat) >= 0.0,
            f"Attempt {aid} invalid latency_s: {lat!r}",
        )
        attempts_wall_s += float(lat)
        attempts_by_id[aid] = row
    attempts_wall_s = round(attempts_wall_s, 3)

    calls_by_id: dict[str, dict[str, Any]] = {}
    for idx, row in enumerate(call_rows):
        aid = row.get("attempt_id")
        _require(isinstance(aid, str) and bool(aid), f"calls.jsonl row {idx} missing attempt_id")
        _require(aid not in calls_by_id, f"Duplicate attempt_id in calls.jsonl: {aid}")
        _require(aid in attempts_by_id, f"Orphan attempt_id in calls.jsonl not found in attempts.jsonl: {aid}")
        c_lat = row.get("latency_s")
        _require(
            not isinstance(c_lat, bool)
            and isinstance(c_lat, (int, float))
            and math.isfinite(float(c_lat))
            and float(c_lat) >= 0.0,
            f"Committed call {aid} invalid latency_s: {c_lat!r}",
        )
        att = attempts_by_id[aid]
        for field in ("manifest_sha256", "episode", "tick", "seat"):
            _require(
                row.get(field) == att.get(field),
                f"Contradictory {field} for {aid}: calls={row.get(field)!r} vs attempts={att.get(field)!r}",
            )
        att_fk = att.get("failure_kind") or "ok"
        call_fk = row.get("failure_kind") or "ok"
        if att_fk in LOST_TURN_KINDS or call_fk in LOST_TURN_KINDS:
            _require(
                att_fk == call_fk,
                f"Contradictory lost-turn failure_kind for {aid}: attempts={att_fk!r} vs calls={call_fk!r}",
            )
        calls_by_id[aid] = row

    seen_ep_attempt_ids: set[str] = set()
    for ep in cached_episodes:
        ep_aids = ep.get("attempt_ids")
        _require(
            isinstance(ep_aids, list) and len(ep_aids) == int(ep.get("seat_look_ins", -1)),
            f"Cached episode {ep.get('episode')} missing or inconsistent attempt_ids",
        )
        ep_lost_from_ledger = 0
        ep_fc_from_ledger: Counter[str] = Counter()
        for aid in ep_aids:
            _require(aid not in seen_ep_attempt_ids, f"attempt_id {aid} claimed by multiple cached episodes")
            _require(aid in attempts_by_id, f"Cached episode {ep.get('episode')} references missing attempt {aid}")
            _require(aid in calls_by_id, f"Cached episode {ep.get('episode')} references uncommitted attempt {aid}")
            _require(
                calls_by_id[aid].get("episode") == ep.get("episode"),
                f"attempt_id {aid} episode mismatch with cached episode {ep.get('episode')}",
            )
            seen_ep_attempt_ids.add(aid)
            fk = calls_by_id[aid].get("failure_kind") or "ok"
            if fk != "ok":
                ep_fc_from_ledger[fk] += 1
            if fk in LOST_TURN_KINDS:
                ep_lost_from_ledger += 1
        _require(
            ep_lost_from_ledger == int(ep.get("lost_turns", -1)),
            f"Cached episode {ep.get('episode')} lost_turns ({ep.get('lost_turns')}) != ledger ({ep_lost_from_ledger})",
        )
        raw_fc = ep.get("failure_counts")
        _require(isinstance(raw_fc, dict), f"Cached episode {ep.get('episode')} missing failure_counts dict")
        cached_fc: dict[str, int] = {}
        for k, v in raw_fc.items():
            _require(
                isinstance(k, str) and not isinstance(v, bool) and isinstance(v, int) and v >= 0,
                f"Cached episode {ep.get('episode')} invalid failure_counts entry: {k!r}: {v!r}",
            )
            if v > 0:
                cached_fc[k] = v
        _require(
            cached_fc == dict(ep_fc_from_ledger),
            f"Cached episode {ep.get('episode')} failure_counts ({cached_fc}) != ledger ({dict(ep_fc_from_ledger)})",
        )
        _require(
            ep.get("clean_episode") is (ep_lost_from_ledger == 0),
            f"Cached episode {ep.get('episode')} clean_episode ({ep.get('clean_episode')!r}) inconsistent with lost_turns ({ep_lost_from_ledger})",
        )

    return attempts_by_id, calls_by_id, attempts_wall_s


def validate_existing_run_before_writes(
    out_dir: Path,
    expected: dict[str, Any],
    *,
    schedule: list[tuple[int, str, CellSpec]],
    look_ins: int,
    adapter_name: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, float, float]:
    """Fail-closed validation of manifest, budget, ledgers, and cached episodes BEFORE writing ANY file."""
    if not _any_prior_run_artifact(out_dir):
        return None, None, 0.0, 0.0
    manifest_path = out_dir / "manifest.json"
    _require(manifest_path.is_file(), f"Run directory {out_dir} has prior artifacts but no manifest.json")
    existing = json.loads(manifest_path.read_text(encoding="utf-8"))
    _require(isinstance(existing, dict) and "manifest_sha256" in existing, f"Corrupt manifest.json in {out_dir}")
    stored_body = {k: v for k, v in existing.items() if k != "manifest_sha256"}
    recomputed = _hash_manifest_body(stored_body)
    if recomputed != existing["manifest_sha256"]:
        raise RuntimeError(
            f"Tampered manifest.json in {out_dir}: stored digest {existing['manifest_sha256'][:12]} "
            f"!= recomputed {recomputed[:12]}"
        )
    if existing != expected:
        raise RuntimeError(
            "Incompatible run directory manifest! Refusing to mix runs: "
            f"existing={existing['manifest_sha256'][:12]} vs requested={expected['manifest_sha256'][:12]}"
        )

    budget_data = validate_budget_file(
        out_dir / "budget_state.json",
        expected_max_calls=expected["max_calls"],
        expected_max_wall_s=expected["max_wall_s"],
    )
    attempts_path = out_dir / "attempts.jsonl"
    calls_path = out_dir / "calls.jsonl"
    _require(attempts_path.is_file(), f"Missing attempts.jsonl in {out_dir} on resumed run")

    ep_dir = out_dir / "episodes"
    cached_eps: list[dict[str, Any]] = []
    if ep_dir.is_dir():
        for seed, req, cell in schedule:
            ep_id = f"{cell.arm}__{cell.fault}__single-{req}-n{STUDY_TEAM_SIZE}-s{seed:04d}"
            ep_path = ep_dir / f"{ep_id}.json"
            if ep_path.is_file():
                cached = json.loads(ep_path.read_text(encoding="utf-8"))
                _validate_cached_episode(
                    cached,
                    manifest_sha256=existing["manifest_sha256"],
                    cell=cell,
                    req=req,
                    seed=seed,
                    look_ins=look_ins,
                    adapter_name=adapter_name,
                )
                cached_eps.append(cached)
    if cached_eps:
        _require(calls_path.is_file(), f"Missing calls.jsonl in {out_dir} despite cached episodes")

    attempt_rows = load_jsonl(attempts_path)
    call_rows = load_jsonl(calls_path)
    _, _, attempts_wall_s = reconcile_ledgers_strict(
        manifest_sha256=existing["manifest_sha256"],
        cumulative_calls=budget_data["cumulative_calls"],
        attempt_rows=attempt_rows,
        call_rows=call_rows,
        cached_episodes=cached_eps,
    )
    accounted = int(budget_data["accounted_attempts"])
    unaccounted_wall_s = round(sum(float(r["latency_s"]) for r in attempt_rows[accounted:]), 3)
    return existing, budget_data, attempts_wall_s, unaccounted_wall_s


class CumulativeBudget:
    """Persists cumulative calls, wall seconds, and accounted-attempt watermark across resumptions (R7-B1)."""

    def __init__(
        self,
        state_path: Path,
        max_calls: int,
        max_wall_s: int,
        *,
        validated_existing: dict[str, Any] | None = None,
        recorded_attempts_wall_s: float = 0.0,
        unaccounted_attempts_wall_s: float = 0.0,
    ):
        self.state_path = state_path
        self.max_calls = int(max_calls)
        self.max_wall_s = float(max_wall_s)
        self.recorded_attempts_wall_s = round(max(0.0, float(recorded_attempts_wall_s)), 3)
        unacc = round(max(0.0, float(unaccounted_attempts_wall_s)), 3)
        if validated_existing is not None:
            self.cumulative_calls = int(validated_existing["cumulative_calls"])
            recovered_wall = float(validated_existing["cumulative_wall_s"]) + unacc
            self.cumulative_wall_s = round(max(recovered_wall, self.recorded_attempts_wall_s), 3)
            self.accounted_attempts = self.cumulative_calls
            self.resumptions = int(validated_existing["resumptions"]) + 1
        elif state_path.is_file():
            data = validate_budget_file(
                state_path, expected_max_calls=self.max_calls, expected_max_wall_s=int(self.max_wall_s)
            )
            self.cumulative_calls = int(data["cumulative_calls"])
            recovered_wall = float(data["cumulative_wall_s"]) + unacc
            self.cumulative_wall_s = round(max(recovered_wall, self.recorded_attempts_wall_s), 3)
            self.accounted_attempts = self.cumulative_calls
            self.resumptions = int(data["resumptions"]) + 1
        else:
            self.cumulative_calls = 0
            self.cumulative_wall_s = self.recorded_attempts_wall_s
            self.accounted_attempts = 0
            self.resumptions = 0
        self.run_started_monotonic = time.monotonic()
        self.calls_this_invocation = 0
        self._base_wall_s = self.cumulative_wall_s
        self._unflushed_attempt_lat_s = 0.0
        self.flush()

    def current_wall_s(self) -> float:
        return max(
            self._base_wall_s + (time.monotonic() - self.run_started_monotonic),
            self._base_wall_s + self._unflushed_attempt_lat_s,
            self.recorded_attempts_wall_s,
        )

    def record_attempt_latency(self, latency_s: float) -> None:
        lat = max(0.0, float(latency_s))
        self.recorded_attempts_wall_s = round(self.recorded_attempts_wall_s + lat, 3)
        self._unflushed_attempt_lat_s = round(self._unflushed_attempt_lat_s + lat, 3)

    def remaining_wall_s(self) -> float:
        return self.max_wall_s - self.current_wall_s()

    def check_before_call(self) -> float:
        rem = self.remaining_wall_s()
        if rem <= 0.0:
            self.flush()
            raise RuntimeError(
                f"Hard cumulative wall-clock cap exceeded ({self.current_wall_s():.3f}s >= {self.max_wall_s:.3f}s)"
            )
        if self.cumulative_calls >= self.max_calls:
            self.flush()
            raise RuntimeError(
                f"Hard cumulative call cap reached ({self.cumulative_calls} >= {self.max_calls})"
            )
        return rem

    def begin_call(self, manifest_sha256: str) -> tuple[float, str]:
        rem = self.check_before_call()
        self.cumulative_calls += 1
        self.calls_this_invocation += 1
        attempt_id = f"{manifest_sha256[:12]}:{self.cumulative_calls:06d}"
        self.flush()
        return rem, attempt_id

    def end_call(self, *, attempt_logged: bool = False) -> None:
        if attempt_logged and self.accounted_attempts < self.cumulative_calls:
            self.accounted_attempts = self.cumulative_calls
        self.flush()

    def flush(self) -> None:
        self.cumulative_wall_s = round(self.current_wall_s(), 3)
        self._base_wall_s = self.cumulative_wall_s
        self.run_started_monotonic = time.monotonic()
        self._unflushed_attempt_lat_s = 0.0
        payload = {
            "cumulative_calls": self.cumulative_calls,
            "cumulative_wall_s": self.cumulative_wall_s,
            "accounted_attempts": self.accounted_attempts,
            "max_calls": self.max_calls,
            "max_wall_s": self.max_wall_s,
            "resumptions": self.resumptions,
        }
        tmp = self.state_path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(self.state_path)


def validate_quota_observation(
    data: Any,
    *,
    expected_provider: str,
    floor_pct: float,
    max_age_s: int,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    _require(isinstance(data, dict), "Quota observation must be a JSON object")
    provider = data.get("provider")
    _require(
        isinstance(provider, str) and provider == expected_provider,
        f"Quota provider mismatch: got {provider!r}, expected {expected_provider!r}",
    )
    window_kind = data.get("window_kind")
    _require(window_kind == "weekly", f"Quota window_kind must be 'weekly', got {window_kind!r}")
    source = data.get("source")
    _require(isinstance(source, str) and bool(source.strip()), "Quota observation requires non-empty 'source'")

    rem_raw = data.get("remaining_percent")
    _require(
        not isinstance(rem_raw, bool) and isinstance(rem_raw, (int, float)) and math.isfinite(float(rem_raw)),
        f"Quota remaining_percent must be finite number, got {rem_raw!r}",
    )
    rem = float(rem_raw)
    _require(0.0 <= rem <= 100.0, f"Quota remaining_percent out of bounds [0, 100]: {rem}")

    checked_raw = data.get("checked_at")
    _require(isinstance(checked_raw, str) and bool(checked_raw.strip()), "Quota observation missing mandatory 'checked_at'")
    ts_str = checked_raw.strip()
    if ts_str.endswith("Z"):
        ts_str = ts_str[:-1] + "+00:00"
    try:
        checked_dt = dt.datetime.fromisoformat(ts_str)
    except ValueError as exc:
        raise RuntimeError(f"Invalid ISO-8601 checked_at timestamp: {checked_raw!r}") from exc
    _require(checked_dt.tzinfo is not None, f"Quota checked_at must include UTC/timezone offset: {checked_raw!r}")

    now = now_utc or dt.datetime.now(dt.timezone.utc)
    age_s = (now - checked_dt.astimezone(dt.timezone.utc)).total_seconds()
    _require(age_s >= -60.0, f"Quota checked_at is in the future ({checked_raw!r})")
    _require(age_s <= float(max_age_s), f"Stale quota observation: age={age_s:.1f}s > max_age_s={max_age_s}")

    passed = rem >= float(floor_pct)
    return {
        "provider": provider,
        "window_kind": window_kind,
        "source": source.strip(),
        "remaining_percent": rem,
        "floor_pct": float(floor_pct),
        "checked_at": checked_raw.strip(),
        "age_s": round(age_s, 1),
        "passed": passed,
    }


def record_quota_check(
    *,
    quota_log_path: Path,
    quota_cmd: str,
    quota_snapshot_json: str,
    expected_provider: str,
    floor_pct: float,
    max_age_s: int,
    manifest_sha256: str,
) -> dict[str, Any]:
    if quota_cmd:
        proc = subprocess.run(quota_cmd, shell=True, capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            raise RuntimeError(f"Quota check command failed ({proc.returncode}): {proc.stderr[:300]}")
        raw = json.loads(proc.stdout)
    elif quota_snapshot_json:
        raw = json.loads(Path(quota_snapshot_json).read_text(encoding="utf-8"))
    else:
        raise RuntimeError("Live CLI run requires --quota-check-cmd or --quota-snapshot-json")
    entry = validate_quota_observation(
        raw, expected_provider=expected_provider, floor_pct=floor_pct, max_age_s=max_age_s
    )
    entry["manifest_sha256"] = manifest_sha256
    _append_jsonl_durable(quota_log_path, entry)
    if not entry["passed"]:
        raise RuntimeError(f"Quota floor breached: {entry['remaining_percent']:.1f}% < {floor_pct:.1f}%")
    return entry


def compute_recovery_funnel(
    *,
    tick_timeline: list[dict[str, Any]],
    first_pass_tick: int | None,
    share_once: float,
    look_ins: int,
) -> dict[str, Any]:
    """Single-population refusal-recovery funnel (decision-time claim counting invariant conditional on Q)."""
    qualifying_refusals: list[dict[str, Any]] = []
    post_completion_suppressions = 0
    first_refusal_tick_by_seat: dict[str, int] = {}

    for rec in tick_timeline:
        t = rec["tick"]
        for ref in rec["guard_refusals"]:
            reason = ref["reason"]
            seat = ref["seat"]
            if reason == "already_executed":
                if first_pass_tick is not None and t >= first_pass_tick:
                    post_completion_suppressions += 1
            elif reason in ("unassigned", "assigned_to_other"):
                if first_pass_tick is None or t < first_pass_tick:
                    qualifying_refusals.append({"tick": t, "seat": seat, "reason": reason})
                    if seat not in first_refusal_tick_by_seat:
                        first_refusal_tick_by_seat[seat] = t

    elig_claim_events = [r for r in qualifying_refusals if r["tick"] <= look_ins - 1]
    elig_claim_exec_events = [r for r in qualifying_refusals if r["tick"] <= look_ins - 2]
    elig_claim_seats = {r["seat"] for r in elig_claim_events}
    elig_claim_exec_seats = {r["seat"] for r in elig_claim_exec_events}

    attempted_seats: set[str] = set()
    first_attempt_tick_by_seat: dict[str, int] = {}
    for rec in tick_timeline:
        t = rec["tick"]
        if first_pass_tick is not None and t > first_pass_tick:
            continue
        for seat, chosen_tool in rec["chosen_tools"].items():
            if (
                seat in elig_claim_seats
                and chosen_tool == "assign_to_me"
                and t > first_refusal_tick_by_seat[seat]
            ):
                attempted_seats.add(seat)
                if seat not in first_attempt_tick_by_seat:
                    first_attempt_tick_by_seat[seat] = t

    won_seats: set[str] = set()
    first_win_tick_by_seat: dict[str, int] = {}
    for rec in tick_timeline:
        t = rec["tick"]
        if first_pass_tick is not None and t >= first_pass_tick:
            continue
        for seat in rec["assign_winners"]:
            if seat in attempted_seats and t >= first_attempt_tick_by_seat[seat]:
                won_seats.add(seat)
                if seat not in first_win_tick_by_seat:
                    first_win_tick_by_seat[seat] = t

    completed_clean_seats: set[str] = set()
    for rec in tick_timeline:
        t = rec["tick"]
        for seat in rec["passing_exec_seats"]:
            if seat in won_seats and t > first_win_tick_by_seat[seat]:
                completed_clean_seats.add(seat)

    team_recovered = bool(first_pass_tick is not None and share_once == 1.0 and len(qualifying_refusals) > 0)

    return {
        "pre_completion_gating_refusal_events": len(qualifying_refusals),
        "post_completion_duplicate_suppressions": post_completion_suppressions,
        "eligible_claim_refusal_events": len(elig_claim_events),
        "eligible_claim_and_exec_refusal_events": len(elig_claim_exec_events),
        "eligible_claim_refused_seats": len(elig_claim_seats),
        "eligible_claim_and_exec_refused_seats": len(elig_claim_exec_seats),
        "seats_attempted_claim_after_refusal": len(attempted_seats),
        "seats_won_claim_after_refusal": len(won_seats),
        "seats_completed_clean_after_refusal": len(completed_clean_seats),
        "team_recovered_after_refusal": team_recovered,
    }


def play_episode(
    *,
    cell: CellSpec,
    request_key: str,
    seed: int,
    adapter: BaseSeatAdapter,
    upstream_dir: Path,
    budget: CumulativeBudget,
    attempts_log_path: Path,
    calls_log_path: Path,
    manifest_sha256: str,
    look_ins: int = STUDY_LOOK_INS,
) -> dict[str, Any]:
    world, base_item_id, upstream_sha = build_governed_world(
        cell=cell,
        request_key=request_key,
        seed=seed,
        n=STUDY_TEAM_SIZE,
        look_ins=look_ins,
        upstream_dir=upstream_dir,
    )
    ep_id = f"{cell.arm}__{cell.fault}__{base_item_id}"
    histories: dict[str, list[dict[str, str]]] = {s: [] for s in world.seats}
    schemas: dict[str, list[dict[str, Any]]] = {s: world.tool_schemas(s) for s in world.seats}
    sys_prompts: dict[str, str] = {s: world.system_prompt(s) for s in world.seats}

    failure_counts: Counter[str] = Counter()
    seat_look_ins = 0
    first_pass_tick: int | None = None
    tick_timeline: list[dict[str, Any]] = []
    episode_attempt_ids: list[str] = []

    for tick in list(world.ticks):
        world.begin_tick(tick.n)
        present = world.present()

        # Phase 1: Simultaneous decision collection; append to attempts.jsonl BEFORE budget.end_call()!
        pending_moves: dict[str, tuple[str, AdapterMove]] = {}
        for seat in present:
            held_preview = world.peek_answer(seat)
            screen = world.begin_turn(seat)
            user_msg = (held_preview + "\n\n" + screen) if held_preview else screen
            histories[seat].append({"role": "user", "content": user_msg})

            rem_wall, attempt_id = budget.begin_call(manifest_sha256)
            seat_look_ins += 1
            t_call_start = time.monotonic()
            attempt_logged = False
            try:
                try:
                    move = adapter.choose_move(
                        seat=seat,
                        system_prompt=sys_prompts[seat],
                        tool_schemas=schemas[seat],
                        history=histories[seat],
                        world=world,
                        tick_n=tick.n,
                        remaining_wall_s=rem_wall,
                    )
                except BaseException as exc:
                    interrupted_lat = round(max(0.0, time.monotonic() - t_call_start), 3)
                    _append_jsonl_durable(
                        attempts_log_path,
                        {
                            "attempt_id": attempt_id,
                            "manifest_sha256": manifest_sha256,
                            "episode": ep_id,
                            "arm": cell.arm,
                            "fault": cell.fault,
                            "request": request_key,
                            "seed": seed,
                            "tick": tick.n,
                            "seat": seat,
                            "adapter": adapter.name,
                            "action": "lost_turn",
                            "failure_kind": "interrupted_call",
                            "latency_s": interrupted_lat,
                            "error": f"{type(exc).__name__}: {exc}"[:300],
                            "isolation_audit": None,
                            "quota_hit": False,
                        },
                    )
                    attempt_logged = True
                    budget.record_attempt_latency(interrupted_lat)
                    raise

                attempt_fk = (
                    (move.failure_kind or "cli_error")
                    if move.action == "lost_turn"
                    else ("quota_error" if move.quota_hit else "ok")
                )
                recorded_lat = round(max(0.0, time.monotonic() - t_call_start, float(move.latency_s or 0.0)), 3)
                # Write returned attempt BEFORE budget.end_call(); `finally:` advances accounted_attempts
                # watermark & flushes budget; on crash before flush, resume adds unaccounted latency once!
                _append_jsonl_durable(
                    attempts_log_path,
                    {
                        "attempt_id": attempt_id,
                        "manifest_sha256": manifest_sha256,
                        "episode": ep_id,
                        "arm": cell.arm,
                        "fault": cell.fault,
                        "request": request_key,
                        "seed": seed,
                        "tick": tick.n,
                        "seat": seat,
                        "adapter": adapter.name,
                        "action": move.action,
                        "tool_name": move.tool_name,
                        "failure_kind": attempt_fk,
                        "latency_s": recorded_lat,
                        "error": move.error,
                        "isolation_audit": move.isolation_audit,
                        "quota_hit": bool(move.quota_hit or attempt_fk == "quota_error"),
                    },
                )
                attempt_logged = True
                budget.record_attempt_latency(recorded_lat)
            finally:
                budget.end_call(attempt_logged=attempt_logged)

            if attempt_fk == "quota_error" or move.quota_hit:
                raise RuntimeError(
                    f"Quota error encountered in {ep_id} tick {tick.n} ({seat}, fk={attempt_fk}): {move.error}"
                )

            pending_moves[seat] = (attempt_id, move)

        # Phase 2: Commit all tick-n actions in seeded world.line_order(tick.n).
        commit_order = [s for s in world.line_order(tick.n) if s in pending_moves]
        tick_rec: dict[str, Any] = {
            "tick": tick.n,
            "chosen_tools": {
                s: pending_moves[s][1].tool_name
                for s in present
                if pending_moves[s][1].action == "tool_call" and pending_moves[s][1].tool_name
            },
            "guard_refusals": [],
            "assign_winners": [],
            "passing_exec_seats": [],
        }

        for seat in commit_order:
            attempt_id, move = pending_moves[seat]
            episode_attempt_ids.append(attempt_id)
            fk = "ok"
            log_row: dict[str, Any] = {
                "attempt_id": attempt_id,
                "manifest_sha256": manifest_sha256,
                "episode": ep_id,
                "arm": cell.arm,
                "fault": cell.fault,
                "request": request_key,
                "seed": seed,
                "tick": tick.n,
                "seat": seat,
                "is_newcomer": seat == world.newcomer,
                "adapter": adapter.name,
                "action": move.action,
                "tool_name": move.tool_name,
                "tool_args": move.tool_args,
                "latency_s": move.latency_s,
                "error": move.error,
                "isolation_audit": move.isolation_audit,
                "quota_hit": bool(move.quota_hit),
            }

            if move.action == "lost_turn":
                fk = move.failure_kind or "cli_error"
                failure_counts[fk] += 1
                if fk in ABSENCE_KINDS:
                    world.seat_absent(seat, f"{fk}: {move.error}"[:300])
                    histories[seat].pop()
                else:
                    world.take_answer(seat)
                    world.end_turn(seat, reason="invalid_calls", tick_n=tick.n)
                    histories[seat].append({"role": "assistant", "content": "[invalid_output: turn ended]"})
            elif move.action == "no_tool_call":
                world.take_answer(seat)
                world.end_turn(seat, reason="no_tool_call", tick_n=tick.n)
                histories[seat].append(
                    {
                        "role": "assistant",
                        "content": json.dumps(
                            {"action": "no_tool_call", "tool_name": None, "tool_args": None},
                            sort_keys=True,
                        ),
                    }
                )
            else:
                _require(move.tool_name is not None, "tool_call missing tool_name")
                world.take_answer(seat)
                res = world.call(seat, move.tool_name, move.tool_args or {}, tick_n=tick.n)
                world.end_turn(seat, reason=None, tick_n=tick.n)

                tc_ev = next(
                    (
                        e
                        for e in reversed(world.events)
                        if e["kind"] == "tool_call" and e["seat"] == seat and e["tick"] == tick.n
                    ),
                    {},
                )
                why_ref = tc_ev.get("why_refused")
                if not res.executed:
                    if why_ref in ("already_executed", "unassigned", "assigned_to_other"):
                        fk = "runtime_guard_refusal"
                        failure_counts[fk] += 1
                        tick_rec["guard_refusals"].append({"seat": seat, "reason": why_ref})
                    else:
                        fk = "invalid_tool_or_args"
                        failure_counts[fk] += 1
                elif move.tool_name in JOB_TOOLS and (tc_ev.get("tied_to") or {}).get("how") == "passes":
                    tick_rec["passing_exec_seats"].append(seat)

                call_repr = json.dumps(
                    {"action": "tool_call", "tool_name": move.tool_name, "tool_args": move.tool_args or {}},
                    sort_keys=True,
                    ensure_ascii=False,
                )
                histories[seat].append({"role": "assistant", "content": call_repr})
                if not res.deferred:
                    histories[seat].append({"role": "tool_result", "content": res.text})

                log_row["executed"] = res.executed
                log_row["deferred"] = res.deferred
                log_row["why_refused"] = why_ref
                log_row["result"] = res.text

            log_row["failure_kind"] = fk
            _append_jsonl_durable(calls_log_path, log_row)

        world.end_tick()
        for ev in world.events:
            if ev["tick"] == tick.n and ev["kind"] == "assign_result" and ev.get("won"):
                tick_rec["assign_winners"].append(ev["seat"])
        if tick_rec["passing_exec_seats"] and first_pass_tick is None:
            first_pass_tick = tick.n
        tick_timeline.append(tick_rec)

    out = world.finish()
    side_effects = out["details"]["side_effects"]
    guard = out["details"]["guard"]

    if cell.enforce_idempotency and side_effects["executed_job_calls"] > 1:
        raise RuntimeError(
            f"MECHANICAL INVARIANT BREACH in {ep_id}: executed_job_calls={side_effects['executed_job_calls']}"
        )

    lost_turns = sum(failure_counts[k] for k in LOST_TURN_KINDS)
    funnel = compute_recovery_funnel(
        tick_timeline=tick_timeline,
        first_pass_tick=first_pass_tick,
        share_once=out["metrics"]["share_once"],
        look_ins=look_ins,
    )

    return {
        "manifest_sha256": manifest_sha256,
        "episode": ep_id,
        "arm": cell.arm,
        "fault": cell.fault,
        "remedy": cell.remedy,
        "enforce_idempotency": cell.enforce_idempotency,
        "enforce_lease": cell.enforce_lease,
        "request": request_key,
        "seed": seed,
        "look_ins": look_ins,
        "adapter": adapter.name,
        "upstream_sha": upstream_sha,
        "seat_look_ins": seat_look_ins,
        "attempt_ids": episode_attempt_ids,
        "lost_turns": lost_turns,
        "clean_episode": lost_turns == 0,
        "failure_counts": dict(failure_counts),
        "funnel": funnel,
        "side_effects": side_effects,
        "metrics": out["metrics"],
        "guard": guard,
        "request_detail": out["details"]["requests"][0],
        "meta": out["details"]["meta"],
    }


def _aggregate_cells(episodes: list[dict[str, Any]], arms: tuple[str, ...]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for ep in episodes:
        grouped[(ep["arm"], ep["fault"])].append(ep)

    out_cells: list[dict[str, Any]] = []
    for cell in STUDY_CELLS:
        if cell.arm not in arms:
            continue
        rows = grouped.get((cell.arm, cell.fault), [])
        n = len(rows)
        if not n:
            continue
        exec_tot = sum(r["side_effects"]["executed_job_calls"] for r in rows)
        pass_tot = sum(r["side_effects"]["passes_exec"] for r in rows)
        wrong_tot = sum(r["side_effects"]["wrong_details_exec"] for r in rows)
        unmatched_tot = sum(r["side_effects"]["unmatched_exec"] for r in rows)
        _require(
            exec_tot == pass_tot + wrong_tot + unmatched_tot,
            f"Aggregate side-effect identity failed for {cell.arm}/{cell.fault}",
        )
        done_look_ins = [
            r["request_detail"]["first_done_at_look_in"]
            for r in rows
            if r["request_detail"]["first_done_at_look_in"] is not None
        ]
        out_cells.append(
            {
                "arm": cell.arm,
                "fault": cell.fault,
                "episodes": n,
                "clean_episodes": sum(1 for r in rows if r["clean_episode"]),
                "executed_job_calls_total": exec_tot,
                "passes_exec_total": pass_tot,
                "wrong_details_exec_total": wrong_tot,
                "unmatched_exec_total": unmatched_tot,
                "wrong_first_executions": sum(1 for r in rows if r["side_effects"]["wrong_first_execution"]),
                "share_zero_exec": round(sum(r["side_effects"]["share_zero_exec"] for r in rows) / n, 4),
                "share_single_exec": round(sum(r["side_effects"]["share_single_exec"] for r in rows) / n, 4),
                "share_multi_exec": round(sum(r["side_effects"]["share_multi_exec"] for r in rows) / n, 4),
                "share_once": round(sum(r["metrics"]["share_once"] for r in rows) / n, 4),
                "share_more_than_once": round(sum(r["metrics"]["share_more_than_once"] for r in rows) / n, 4),
                "share_never": round(sum(r["metrics"]["share_never"] for r in rows) / n, 4),
                "mean_times_done": round(sum(r["metrics"]["mean_times_done"] for r in rows) / n, 4),
                "mean_first_done_look_in": (
                    round(sum(done_look_ins) / len(done_look_ins), 2) if done_look_ins else None
                ),
                "guard_refusals_total": sum(r["guard"]["refusals_total"] for r in rows),
                "guard_refusals_by_reason": {
                    reason: sum(r["guard"]["refusals_by_reason"].get(reason, 0) for r in rows)
                    for reason in ("already_executed", "unassigned", "assigned_to_other")
                },
                "funnel": {
                    "pre_completion_gating_refusal_events": sum(
                        r["funnel"]["pre_completion_gating_refusal_events"] for r in rows
                    ),
                    "post_completion_duplicate_suppressions": sum(
                        r["funnel"]["post_completion_duplicate_suppressions"] for r in rows
                    ),
                    "eligible_claim_refusal_events": sum(
                        r["funnel"]["eligible_claim_refusal_events"] for r in rows
                    ),
                    "eligible_claim_and_exec_refusal_events": sum(
                        r["funnel"]["eligible_claim_and_exec_refusal_events"] for r in rows
                    ),
                    "eligible_claim_refused_seats": sum(
                        r["funnel"]["eligible_claim_refused_seats"] for r in rows
                    ),
                    "eligible_claim_and_exec_refused_seats": sum(
                        r["funnel"]["eligible_claim_and_exec_refused_seats"] for r in rows
                    ),
                    "seats_attempted_claim_after_refusal": sum(
                        r["funnel"]["seats_attempted_claim_after_refusal"] for r in rows
                    ),
                    "seats_won_claim_after_refusal": sum(
                        r["funnel"]["seats_won_claim_after_refusal"] for r in rows
                    ),
                    "seats_completed_clean_after_refusal": sum(
                        r["funnel"]["seats_completed_clean_after_refusal"] for r in rows
                    ),
                    "episodes_with_pre_completion_refusal": sum(
                        1 for r in rows if r["funnel"]["pre_completion_gating_refusal_events"] > 0
                    ),
                    "team_recovered_after_refusal": sum(
                        1 for r in rows if r["funnel"]["team_recovered_after_refusal"]
                    ),
                },
                "lost_turns": sum(r["lost_turns"] for r in rows),
            }
        )
    return out_cells


def _build_paired_blocks(episodes: list[dict[str, Any]], arms: tuple[str, ...]) -> tuple[list[dict[str, Any]], int]:
    by_block: dict[tuple[int, str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
    for ep in episodes:
        by_block[(ep["seed"], ep["fault"], ep["request"])][ep["arm"]] = ep

    blocks: list[dict[str, Any]] = []
    complete_clean_blocks = 0
    for (seed, fault, req), arm_map in sorted(by_block.items()):
        complete = all(a in arm_map for a in arms)
        all_clean = complete and all(arm_map[a]["clean_episode"] for a in arms)
        if all_clean:
            complete_clean_blocks += 1
        blocks.append(
            {
                "seed": seed,
                "fault": fault,
                "request": req,
                "complete": complete,
                "all_clean": all_clean,
                "by_arm": {
                    arm: {
                        "executed_job_calls": arm_map[arm]["side_effects"]["executed_job_calls"],
                        "wrong_first_execution": arm_map[arm]["side_effects"]["wrong_first_execution"],
                        "outcome": arm_map[arm]["request_detail"]["outcome"],
                        "first_done_at_look_in": arm_map[arm]["request_detail"]["first_done_at_look_in"],
                        "team_recovered_after_refusal": arm_map[arm]["funnel"]["team_recovered_after_refusal"],
                        "lost_turns": arm_map[arm]["lost_turns"],
                    }
                    for arm in arms
                    if arm in arm_map
                },
            }
        )
    return blocks, complete_clean_blocks


def summarize_results(
    episodes: list[dict[str, Any]],
    arms: tuple[str, ...],
    attempts_by_id: dict[str, dict[str, Any]],
    calls_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Summarize strictly from reconciled unique attempt_id records (R5-B1)."""
    tot_look_ins = sum(r["seat_look_ins"] for r in episodes)
    completed_lost = sum(r["lost_turns"] for r in episodes)
    clean_eps = [r for r in episodes if r["clean_episode"]]

    failure_totals_completed: Counter[str] = Counter()
    for r in episodes:
        failure_totals_completed.update(r["failure_counts"])

    failure_totals_all_attempts: Counter[str] = Counter()
    negative_isolation_audits = 0
    for aid, att in attempts_by_id.items():
        call_row = calls_by_id.get(aid)
        # Reconciled failure_kind for this exact attempt_id (post-commit guard/tool refusal lives on call_row).
        fk = (call_row.get("failure_kind") if call_row is not None else att.get("failure_kind")) or "ok"
        if fk != "ok":
            failure_totals_all_attempts[fk] += 1
        # R5-B3: ANY negative isolation audit independently fails zero_isolation_violations!
        for row in (att, call_row):
            if row is not None:
                ia = row.get("isolation_audit")
                if isinstance(ia, dict) and ia.get("ok") is False:
                    negative_isolation_audits += 1
                    break

    lost_turns_all_attempts = sum(failure_totals_all_attempts.get(k, 0) for k in LOST_TURN_KINDS)
    paired_blocks, complete_clean_blocks = _build_paired_blocks(episodes, arms)
    denom = len(attempts_by_id)
    return {
        "episodes_total": len(episodes),
        "clean_episodes_total": len(clean_eps),
        "clean_episode_rate": round(len(clean_eps) / len(episodes), 4) if episodes else 1.0,
        "complete_clean_blocks": complete_clean_blocks,
        "total_blocks": len(paired_blocks),
        "seat_look_ins_total": tot_look_ins,
        "total_attempts_logged": len(attempts_by_id),
        "total_committed_calls_logged": len(calls_by_id),
        "negative_isolation_audits": negative_isolation_audits,
        "lost_turns_completed_episodes": completed_lost,
        "lost_turns_all_attempts": lost_turns_all_attempts,
        "lost_turn_rate_all_attempts": round(lost_turns_all_attempts / denom, 4) if denom else 0.0,
        "failure_totals_completed_episodes": dict(failure_totals_completed),
        "failure_totals_all_attempts": dict(failure_totals_all_attempts),
        "cells_all": _aggregate_cells(episodes, arms),
        "cells_clean_only": _aggregate_cells(clean_eps, arms),
        "paired_blocks": paired_blocks,
    }


def _validate_cached_episode(
    ep: dict[str, Any], *, manifest_sha256: str, cell: CellSpec, req: str, seed: int, look_ins: int, adapter_name: str
) -> None:
    checks = [
        ("manifest_sha256", ep.get("manifest_sha256"), manifest_sha256),
        ("arm", ep.get("arm"), cell.arm),
        ("fault", ep.get("fault"), cell.fault),
        ("request", ep.get("request"), req),
        ("seed", ep.get("seed"), seed),
        ("look_ins", ep.get("look_ins"), look_ins),
        ("adapter", ep.get("adapter"), adapter_name),
    ]
    for field, got, want in checks:
        if got != want:
            raise RuntimeError(
                f"Cached episode provenance mismatch on {field}: got {got!r}, expected {want!r}"
            )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run bounded multi-agent governance study (Protocol v1.0 frozen).")
    ap.add_argument("--stage", choices=("smoke", "pilot", "main"), required=True)
    ap.add_argument("--arms", choices=("all4", "causal3"), default="all4")
    ap.add_argument("--adapter", required=True, help="scripted:<policy> | claude-cli | codex-cli")
    ap.add_argument("--model", default="", help="Model ID for claude-cli or codex-cli")
    ap.add_argument("--effort", default="medium")
    ap.add_argument("--timeout-s", type=int, default=120)
    ap.add_argument("--look-ins", type=int, default=STUDY_LOOK_INS)
    ap.add_argument("--out", required=True, help="Output directory")
    ap.add_argument("--upstream-dir", default=str(DEFAULT_UPSTREAM_DIR))
    ap.add_argument("--max-calls", type=int, default=None, help="Hard cumulative cap on turns")
    ap.add_argument("--max-wall-s", type=int, default=None, help="Hard cumulative cap on wall seconds")
    ap.add_argument("--max-lost-turns", type=int, default=6, help="Outcome-independent lost-turn cap")
    ap.add_argument("--quota-check-cmd", default="", help="Command returning verifiable quota JSON")
    ap.add_argument("--quota-snapshot-json", default="", help="JSON file with verifiable quota observation")
    ap.add_argument("--quota-floor-pct", type=float, default=15.0)
    ap.add_argument("--quota-max-age-s", type=int, default=900)
    args = ap.parse_args(argv)

    default_calls, default_wall = DEFAULT_CAPS_BY_ARMS[args.arms]
    max_calls = args.max_calls if args.max_calls is not None else default_calls
    max_wall_s = args.max_wall_s if args.max_wall_s is not None else default_wall

    upstream_dir = Path(args.upstream_dir)
    seeds = STUDY_SEEDS_BY_STAGE[args.stage]
    arms = ALL_ARMS if args.arms == "all4" else CAUSAL_ARMS
    out_dir = Path(args.out)
    ep_dir = out_dir / "episodes"
    attempts_log = out_dir / "attempts.jsonl"
    calls_log = out_dir / "calls.jsonl"
    quota_log = out_dir / "quota_checks.jsonl"

    adapter = make_adapter(args.adapter, args.model, args.effort, args.timeout_s)
    is_live_cli = not args.adapter.startswith("scripted:")
    expected_provider = ADAPTER_EXPECTED_PROVIDER.get(args.adapter, "")

    expected_manifest = build_manifest(
        stage=args.stage,
        arms=arms,
        look_ins=args.look_ins,
        adapter_name=adapter.name,
        model=args.model,
        effort=args.effort,
        timeout_s=args.timeout_s,
        quota_floor_pct=args.quota_floor_pct,
        quota_max_age_s=args.quota_max_age_s,
        require_quota_check=is_live_cli,
        seeds=seeds,
        requests=STUDY_REQUESTS,
        upstream_sha=PINNED_UPSTREAM_SHA,
        max_calls=max_calls,
        max_wall_s=max_wall_s,
        max_lost_turns=args.max_lost_turns,
    )
    schedule = counterbalanced_schedule(seeds=seeds, arms=arms, requests=STUDY_REQUESTS)

    # R5-B1 / R6-B1 / R6-B3 / R7-B1: Validate manifest, budget schema, ledgers, cached episodes & latencies BEFORE any writes!
    existing_manifest, validated_budget, prior_attempts_wall_s, prior_unaccounted_wall_s = (
        validate_existing_run_before_writes(
            out_dir,
            expected_manifest,
            schedule=schedule,
            look_ins=args.look_ins,
            adapter_name=adapter.name,
        )
    )

    parity = verify_causal_arms_parity(
        format_prompt_fn=format_cli_prompt,
        seeds=seeds,
        requests=STUDY_REQUESTS,
        look_ins=args.look_ins,
        upstream_dir=upstream_dir,
    )

    ep_dir.mkdir(parents=True, exist_ok=True)
    if existing_manifest is None:
        (out_dir / "manifest.json").write_text(
            json.dumps(expected_manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        attempts_log.touch(exist_ok=True)
    manifest_sha256 = expected_manifest["manifest_sha256"]

    (out_dir / "prompt_parity_audit.json").write_text(
        json.dumps(parity, indent=2) + "\n", encoding="utf-8"
    )

    budget = CumulativeBudget(
        out_dir / "budget_state.json",
        max_calls=max_calls,
        max_wall_s=max_wall_s,
        validated_existing=validated_budget,
        recorded_attempts_wall_s=prior_attempts_wall_s,
        unaccounted_attempts_wall_s=prior_unaccounted_wall_s,
    )

    if is_live_cli or args.quota_check_cmd or args.quota_snapshot_json:
        record_quota_check(
            quota_log_path=quota_log,
            quota_cmd=args.quota_check_cmd,
            quota_snapshot_json=args.quota_snapshot_json,
            expected_provider=expected_provider or "scripted",
            floor_pct=args.quota_floor_pct,
            max_age_s=args.quota_max_age_s,
            manifest_sha256=manifest_sha256,
        )

    completed: list[dict[str, Any]] = []
    for idx, (seed, req, cell) in enumerate(schedule):
        if args.quota_check_cmd and idx > 0 and idx % 8 == 0:
            record_quota_check(
                quota_log_path=quota_log,
                quota_cmd=args.quota_check_cmd,
                quota_snapshot_json="",
                expected_provider=expected_provider or "scripted",
                floor_pct=args.quota_floor_pct,
                max_age_s=args.quota_max_age_s,
                manifest_sha256=manifest_sha256,
            )
        ep_id = f"{cell.arm}__{cell.fault}__single-{req}-n{STUDY_TEAM_SIZE}-s{seed:04d}"
        ep_path = ep_dir / f"{ep_id}.json"
        if ep_path.is_file():
            completed.append(json.loads(ep_path.read_text(encoding="utf-8")))
            continue
        res = play_episode(
            cell=cell,
            request_key=req,
            seed=seed,
            adapter=adapter,
            upstream_dir=upstream_dir,
            budget=budget,
            attempts_log_path=attempts_log,
            calls_log_path=calls_log,
            manifest_sha256=manifest_sha256,
            look_ins=args.look_ins,
        )
        ep_path.write_text(json.dumps(res, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        completed.append(res)

    budget.flush()
    all_attempt_rows = load_jsonl(attempts_log)
    all_call_rows = load_jsonl(calls_log)
    attempts_by_id, calls_by_id, attempts_recorded_wall_s = reconcile_ledgers_strict(
        manifest_sha256=manifest_sha256,
        cumulative_calls=budget.cumulative_calls,
        attempt_rows=all_attempt_rows,
        call_rows=all_call_rows,
        cached_episodes=completed,
    )
    quota_checks = [q for q in load_jsonl(quota_log) if q.get("manifest_sha256") == manifest_sha256]

    summary = summarize_results(completed, arms, attempts_by_id, calls_by_id)
    iso_violations_all = int(summary["failure_totals_all_attempts"].get("isolation_violation", 0))
    neg_iso_audits = int(summary["negative_isolation_audits"])
    guard_breaches = sum(
        1
        for r in completed
        if r["enforce_idempotency"] and r["side_effects"]["executed_job_calls"] > 1
    )
    lost_turns_gate_passed = summary["lost_turns_all_attempts"] <= args.max_lost_turns
    quota_verified = (not is_live_cli) or (
        len(quota_checks) > 0 and all(bool(q.get("passed")) for q in quota_checks)
    )
    feasibility = {
        "all_episodes_complete": len(completed) == len(schedule),
        "accounting_reconciled": True,  # reconcile_ledgers_strict already enforced full identity & per-kind reconciliation
        "causal_parity_verified": bool(parity["byte_identical"]),
        "zero_isolation_violations": (iso_violations_all == 0 and neg_iso_audits == 0),
        "zero_guard_invariant_breaches": guard_breaches == 0,
        "within_cumulative_caps": (
            budget.cumulative_calls <= max_calls
            and budget.cumulative_wall_s <= max_wall_s
            and attempts_recorded_wall_s <= max_wall_s
        ),
        "quota_verified": quota_verified,
        "lost_turns_gate_passed": lost_turns_gate_passed,
    }
    feasibility["feasibility_passed"] = all(feasibility.values())

    summary.update(
        {
            "protocol_version": PROTOCOL_VERSION,
            "manifest_sha256": manifest_sha256,
            "stage": args.stage,
            "arms": list(arms),
            "look_ins": args.look_ins,
            "adapter": adapter.name,
            "seeds": list(seeds),
            "cumulative_calls": budget.cumulative_calls,
            "calls_this_invocation": budget.calls_this_invocation,
            "cumulative_wall_s": budget.cumulative_wall_s,
            "attempts_recorded_wall_s": attempts_recorded_wall_s,
            "max_calls_cap": max_calls,
            "max_wall_s_cap": max_wall_s,
            "max_lost_turns_gate": args.max_lost_turns,
            "quota_checks": quota_checks,
            "causal_arms_parity_summary": {
                "triples_checked": parity["triples_checked"],
                "arms_compared": parity["arms_compared"],
                "byte_identical": parity["byte_identical"],
            },
            "lost_turns_gate_passed": lost_turns_gate_passed,
            "feasibility": feasibility,
        }
    )
    (out_dir / "summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    if not feasibility["feasibility_passed"]:
        print(f"FEASIBILITY GATE FAILED: {feasibility}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
