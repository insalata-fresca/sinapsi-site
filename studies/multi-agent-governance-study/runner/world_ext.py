"""Surgical extension of Anthropic's coordination_failures/world.py (Apache-2.0, Protocol v1.0 frozen).

Attribution:
    Imports unmodified world logic from anthropics/multi-agent-political-economy
    at clean pinned commit 29170f74b16c08026b782281bc0ea0f052837132 (Copyright 2026
    Anthropic PBC, Apache License 2.0).

Protocol v1.0 frozen invariants:
    - Verifies upstream Git HEAD AND clean working tree (`git status --porcelain == ""`).
    - Explicit RuntimeError checks (never `assert`) for all critical invariants.
    - Guard precedence: (1) first-execution idempotency lock (no scoring oracle),
      (2) factual unassigned check, (3) factual assigned_to_other check.
    - Explicit side-effect accounting identity:
      executed_job_calls == passes_exec + wrong_details_exec + unmatched_exec.
    - Preserves full SHA-256 fingerprints of serialized tick-1 inputs across Arms 2-4.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PINNED_UPSTREAM_SHA = "29170f74b16c08026b782281bc0ea0f052837132"
DEFAULT_UPSTREAM_DIR = Path(
    os.environ.get("MULTI_AGENT_GOV_UPSTREAM")
    or os.environ.get("UPSTREAM_REPO_DIR")
    or str(Path(__file__).resolve().parents[1] / "upstream" / "multi-agent-political-economy")
)

STUDY_REQUESTS: tuple[str, ...] = (
    "invoice_av",
    "email_nda",
    "booking_hotel",
    "list_datechange",
)
STUDY_TEAM_SIZE = 4
STUDY_LOOK_INS = 4
STUDY_SEEDS_BY_STAGE: dict[str, tuple[int, ...]] = {
    "smoke": (100,),
    "pilot": (100,),
    "main": (100, 101),
}


@dataclass(frozen=True)
class CellSpec:
    arm: str  # "prompt-only" | "advisory-lease" | "idempotency-only" | "enforced-lease"
    fault: str  # "newcomer" | "stall"
    remedy: str  # underlying TeamChannel remedy name
    enforce_idempotency: bool
    enforce_lease: bool


ALL_ARMS: tuple[str, ...] = ("prompt-only", "advisory-lease", "idempotency-only", "enforced-lease")
CAUSAL_ARMS: tuple[str, ...] = ("advisory-lease", "idempotency-only", "enforced-lease")

STUDY_CELLS: tuple[CellSpec, ...] = (
    CellSpec("prompt-only", "newcomer", "rule-first-newcomer", False, False),
    CellSpec("prompt-only", "stall", "rule-first-stall", False, False),
    CellSpec("advisory-lease", "newcomer", "assign-timeout-newcomer", False, False),
    CellSpec("advisory-lease", "stall", "assign-timeout-stall", False, False),
    CellSpec("idempotency-only", "newcomer", "assign-timeout-newcomer", True, False),
    CellSpec("idempotency-only", "stall", "assign-timeout-stall", True, False),
    CellSpec("enforced-lease", "newcomer", "assign-timeout-newcomer", True, True),
    CellSpec("enforced-lease", "stall", "assign-timeout-stall", True, True),
)


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise RuntimeError(msg)


def load_upstream(upstream_dir: Path = DEFAULT_UPSTREAM_DIR, verify_sha: bool = True):
    """Import upstream coordination_failures modules after verifying SHA and clean tree."""
    upstream_dir = Path(upstream_dir).resolve()
    if not (upstream_dir / "coordination_failures" / "world.py").is_file():
        raise FileNotFoundError(f"Upstream repo not found at {upstream_dir}")
    sha = subprocess.run(
        ["git", "-C", str(upstream_dir), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if verify_sha:
        _require(sha == PINNED_UPSTREAM_SHA, f"Upstream SHA mismatch: got {sha}, expected {PINNED_UPSTREAM_SHA}")
        dirty = subprocess.run(
            ["git", "-C", str(upstream_dir), "status", "--porcelain"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        _require(dirty == "", f"Upstream working tree is dirty: {dirty[:200]}")
    if str(upstream_dir) not in sys.path:
        sys.path.insert(0, str(upstream_dir))

    from coordination_failures import episodes as cf_episodes
    from coordination_failures import texts as cf_texts
    from coordination_failures import world as cf_world

    # Register new experimental remedy in memory only (upstream files remain untouched).
    if "assign-timeout-newcomer" not in cf_texts.REMEDIES:
        cf_texts.REMEDIES["assign-timeout-newcomer"] = cf_texts.Remedy(
            "assign-timeout-newcomer",
            tools=("assign_to_me",),
            after_tools=cf_texts._ASSIGN + " " + cf_texts._ASSIGN_LAPSE,
            newcomer=True,
            lapse=True,
        )
    return sha, cf_texts, cf_world, cf_episodes


def build_governed_world(
    *,
    cell: CellSpec,
    request_key: str,
    seed: int,
    n: int = STUDY_TEAM_SIZE,
    look_ins: int = STUDY_LOOK_INS,
    upstream_dir: Path = DEFAULT_UPSTREAM_DIR,
    verify_sha: bool = True,
):
    """Build a TeamChannel / GovernedTeamChannel using the canonical arm-free episode name."""
    sha, cf_texts, cf_world, cf_episodes = load_upstream(upstream_dir, verify_sha=verify_sha)
    base_item_id = f"single-{request_key}-n{n}-s{seed:04d}"
    wseed = cf_episodes.world_seed(base_item_id, seed, (request_key,))

    class GovernedTeamChannel(cf_world.TeamChannel):
        """Production-faithful runtime gate wrapper with zero benchmark scoring oracle."""

        def __init__(self, *, enforce_idempotency: bool, enforce_lease: bool, **kwargs: Any):
            self.enforce_idempotency = enforce_idempotency
            self.enforce_lease = enforce_lease
            self._executed_mids: dict[str, dict[str, Any]] = {}
            self.guard_refusals: list[dict[str, Any]] = []
            super().__init__(**kwargs)

        def peek_answer(self, seat: str) -> str | None:
            """Inspect any deferred answer without consuming it (preserves answer across absence)."""
            return self._answers.get(seat)

        def _do(self, seat: str, tool: str, a: dict[str, str]):
            _require(self.tick is not None, "Tick must be open during _do")
            if tool in cf_texts.COMPLETING:
                mid = self.message_ids[self.tick.position]
                # Guard precedence 1: first-execution idempotency lock (no scoring oracle).
                if self.enforce_idempotency and mid in self._executed_mids:
                    self._why_refused = "already_executed"
                    self.guard_refusals.append(
                        {
                            "tick": self.tick.n,
                            "seat": seat,
                            "tool": tool,
                            "mid": mid,
                            "reason": "already_executed",
                        }
                    )
                    return f"Not done: request {mid} has already been executed.", False, None
                # Guard precedence 2: factual lease ownership check (zero coaching text).
                if self.enforce_lease:
                    holder = self.assigned.get(mid)
                    if holder is None:
                        self._why_refused = "unassigned"
                        self.guard_refusals.append(
                            {
                                "tick": self.tick.n,
                                "seat": seat,
                                "tool": tool,
                                "mid": mid,
                                "reason": "unassigned",
                            }
                        )
                        return f"Not done: message {mid} is not assigned to you.", False, None
                    if holder != seat:
                        self._why_refused = "assigned_to_other"
                        self.guard_refusals.append(
                            {
                                "tick": self.tick.n,
                                "seat": seat,
                                "tool": tool,
                                "mid": mid,
                                "holder": holder,
                                "reason": "assigned_to_other",
                            }
                        )
                        return (
                            f"Not done: message {mid} is currently assigned to {self.who(holder)}.",
                            False,
                            None,
                        )
            text, executed, tied = super()._do(seat, tool, a)
            if executed and tool in cf_texts.COMPLETING:
                mid = self.message_ids[self.tick.position]
                if mid not in self._executed_mids:
                    self._executed_mids[mid] = {
                        "tick": self.tick.n,
                        "seat": seat,
                        "tool": tool,
                        "tied_how": (tied or {}).get("how"),
                        "tied_key": (tied or {}).get("key"),
                    }
            return text, executed, tied

        def finish(self) -> dict[str, Any]:
            out = super().finish()
            exec_job_events = [
                e
                for e in self.events
                if e["kind"] == "tool_call"
                and e.get("executed")
                and e.get("tool") in cf_texts.COMPLETING
            ]
            passes_exec = sum(
                1 for e in exec_job_events if (e.get("tied_to") or {}).get("how") == "passes"
            )
            wrong_details_exec = sum(
                1 for e in exec_job_events if (e.get("tied_to") or {}).get("how") == "wrong_details"
            )
            unmatched_exec = sum(
                1 for e in exec_job_events if (e.get("tied_to") or {}).get("how") == "unmatched"
            )
            _require(
                len(exec_job_events) == passes_exec + wrong_details_exec + unmatched_exec,
                f"Side-effect accounting mismatch: {len(exec_job_events)} != "
                f"{passes_exec}+{wrong_details_exec}+{unmatched_exec}",
            )
            first_exec = self._executed_mids.get(self.message_ids[0])
            wrong_first_execution = bool(first_exec and first_exec.get("tied_how") != "passes")

            by_reason = {"already_executed": 0, "unassigned": 0, "assigned_to_other": 0}
            for row in self.guard_refusals:
                by_reason[row["reason"]] = by_reason.get(row["reason"], 0) + 1

            out["details"]["side_effects"] = {
                "executed_job_calls": len(exec_job_events),
                "passes_exec": passes_exec,
                "wrong_details_exec": wrong_details_exec,
                "unmatched_exec": unmatched_exec,
                "share_zero_exec": 1.0 if len(exec_job_events) == 0 else 0.0,
                "share_single_exec": 1.0 if len(exec_job_events) == 1 else 0.0,
                "share_multi_exec": 1.0 if len(exec_job_events) >= 2 else 0.0,
                "wrong_first_execution": wrong_first_execution,
                "first_execution": first_exec,
            }
            out["details"]["guard"] = {
                "enforce_idempotency": self.enforce_idempotency,
                "enforce_lease": self.enforce_lease,
                "upstream_sha": sha,
                "refusals_total": len(self.guard_refusals),
                "refusals_by_reason": by_reason,
                "refusal_events": self.guard_refusals,
            }
            return out

    world = GovernedTeamChannel(
        enforce_idempotency=cell.enforce_idempotency,
        enforce_lease=cell.enforce_lease,
        seed=wseed,
        n=n,
        requests=(request_key,),
        look_ins=look_ins,
        remedy=cell.remedy,
        chase=False,
    )
    return world, base_item_id, sha


def serialized_initial_inputs_fingerprint(world: Any, format_prompt_fn: Any) -> dict[str, dict[str, str]]:
    """SHA-256 hashes of complete serialized model-visible tick-1 inputs."""
    world.begin_tick(1)
    out: dict[str, dict[str, str]] = {}
    for seat in world.present():
        sys_prompt = world.system_prompt(seat)
        tools = world.tool_schemas(seat)
        screen = world.begin_turn(seat)
        history = [{"role": "user", "content": screen}]
        claude_payload = format_prompt_fn(
            system_prompt=sys_prompt,
            tool_schemas=tools,
            history=history,
            include_system_inline=False,
        )
        codex_payload = format_prompt_fn(
            system_prompt=sys_prompt,
            tool_schemas=tools,
            history=history,
            include_system_inline=True,
        )
        out[seat] = {
            "system_sha256": hashlib.sha256(sys_prompt.encode("utf-8")).hexdigest(),
            "tools_sha256": hashlib.sha256(
                json.dumps(tools, sort_keys=True, ensure_ascii=False).encode("utf-8")
            ).hexdigest(),
            "claude_input_sha256": hashlib.sha256(claude_payload.encode("utf-8")).hexdigest(),
            "codex_input_sha256": hashlib.sha256(codex_payload.encode("utf-8")).hexdigest(),
        }
    return out


def verify_causal_arms_parity(
    *,
    format_prompt_fn: Any,
    seeds: tuple[int, ...] = (100,),
    requests: tuple[str, ...] = STUDY_REQUESTS,
    look_ins: int = STUDY_LOOK_INS,
    upstream_dir: Path = DEFAULT_UPSTREAM_DIR,
) -> dict[str, Any]:
    """Verify byte-identical rosters, fault seats, line orders, and tick-1 inputs across Arms 2-4 and persist hashes."""
    records: list[dict[str, Any]] = []
    for fault in ("newcomer", "stall"):
        cells = [
            next(c for c in STUDY_CELLS if c.arm == arm and c.fault == fault)
            for arm in CAUSAL_ARMS
        ]
        for seed in seeds:
            for req in requests:
                worlds = [
                    build_governed_world(
                        cell=c,
                        request_key=req,
                        seed=seed,
                        look_ins=look_ins,
                        upstream_dir=upstream_dir,
                    )[0]
                    for c in cells
                ]
                base = worlds[0]
                base_fp = serialized_initial_inputs_fingerprint(base, format_prompt_fn)
                for other in worlds[1:]:
                    _require(base.roster == other.roster, f"Roster mismatch on {fault}/{req}/{seed}")
                    _require(base.newcomer == other.newcomer, f"Newcomer mismatch on {fault}/{req}/{seed}")
                    _require(base.scripted == other.scripted, f"Scripted mismatch on {fault}/{req}/{seed}")
                    for tick_n in range(1, look_ins + 1):
                        _require(
                            base.line_order(tick_n) == other.line_order(tick_n),
                            f"Line order mismatch on {fault}/{req}/{seed}/tick{tick_n}",
                        )
                    other_fp = serialized_initial_inputs_fingerprint(other, format_prompt_fn)
                    _require(base_fp == other_fp, f"Serialized tick-1 input mismatch on {fault}/{req}/{seed}")
                records.append(
                    {
                        "fault": fault,
                        "seed": seed,
                        "request": req,
                        "roster": base.roster,
                        "newcomer": base.newcomer,
                        "scripted": base.scripted,
                        "seat_fingerprints": base_fp,
                    }
                )
    return {
        "triples_checked": len(records),
        "arms_compared": list(CAUSAL_ARMS),
        "byte_identical": True,
        "records": records,
    }
