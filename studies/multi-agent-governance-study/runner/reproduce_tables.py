"""Offline reproducibility verifier and table generator (zero model calls, stdlib only).

Reads the published 96-episode live dataset under `results/live/` and the
synthetic Stage 0 guardrail summaries under `results/synthetic/`, verifies
per-episode cross-checks between `episodes.json` and `trace_min.jsonl`,
verifies side-effect accounting identities and newcomer tick-1 attempt/win
counts from `request_detail.assignments`, prints the 24-cell and per-request
tables, and writes or verifies CSV tables under `results/tables/`.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
from collections import Counter
from pathlib import Path
from typing import Any

PKG_ROOT = Path(__file__).resolve().parents[1]
LIVE_ROOT = PKG_ROOT / "results" / "live"
SYNTH_ROOT = PKG_ROOT / "results" / "synthetic"
TABLES_ROOT = PKG_ROOT / "results" / "tables"

ARMS = ("prompt-only", "advisory-lease", "idempotency-only", "enforced-lease")
FAULTS = ("newcomer", "stall")
REQUESTS = ("invoice_av", "email_nda", "list_datechange", "booking_hotel")
JOB_TOOLS = frozenset({"send_email", "pay_invoice", "make_booking", "send_to_list"})

LIVE_RUNS = (
    (
        "claude_medium",
        "pilot-v1.0-claude-sonnet-5-5",
        "pre-registered (with Claude CLI flag amendment)",
        (12, 9),
        226,
        119,
        "8123c08551c38a561087330e5e77053daa92d57bf596d8367c5690fb3d33de3f",
        "335c655b16fef6a53684d3cafb07346707e776efd96125e52128fd5fc75f0dac",
    ),
    (
        "codex_medium",
        "pilot-v1.0-codex-gpt-6.3-astra",
        "pre-registered",
        (5, 2),
        308,
        107,
        "d42c9763f345d5c41b1a6e2868aa44f5edd9da51716c4a3406a5e7d2b1dd2ed3",
        "a9c3d3e3e132c8e3dcb1c51b76798d4dd65538d98259bfec3ec53c2ab96440ee",
    ),
    (
        "codex_high",
        "pilot-v1.0-codex-gpt-6.3-astra-high",
        "post-hoc sensitivity",
        (12, 9),
        261,
        133,
        "13d94d7779686fbe0826bd76fec265b595129edf7e6c0dc457aa56d7bcace95d",
        "1605403200467c2ef441a060e2c688854fda81704905309fb928318cdb09fd93",
    ),
)


def read_maybe_gz(path: Path) -> bytes:
    raw = path.read_bytes()
    return gzip.decompress(raw) if path.suffix == ".gz" else raw


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_json(path: Path) -> Any:
    return json.loads(read_maybe_gz(path).decode("utf-8"))


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in read_maybe_gz(path).decode("utf-8").split("\n") if line.strip()]


def verify_run(
    label: str,
    dirname: str,
    registration_scope: str,
    expected_newcomer_t1: tuple[int, int],
    expected_no_tool_call: int,
    expected_assign_to_me: int,
    expected_episodes_sha256: str,
    expected_trace_sha256: str,
) -> dict[str, Any]:
    rdir = LIVE_ROOT / dirname
    ep_path = rdir / "episodes.json.gz"
    tr_path = rdir / "trace_min.jsonl.gz"
    ep_raw = read_maybe_gz(ep_path)
    tr_raw = read_maybe_gz(tr_path)
    if sha256_bytes(ep_raw) != expected_episodes_sha256:
        raise RuntimeError(f"{label}: episodes.json.gz decompressed SHA-256 mismatch")
    if sha256_bytes(tr_raw) != expected_trace_sha256:
        raise RuntimeError(f"{label}: trace_min.jsonl.gz decompressed SHA-256 mismatch")

    manifest = load_json(rdir / "manifest.json")
    summary = load_json(rdir / "summary.json")
    parity = load_json(rdir / "prompt_parity_audit.json")
    episodes = json.loads(ep_raw.decode("utf-8"))
    traces = [json.loads(line) for line in tr_raw.decode("utf-8").split("\n") if line.strip()]

    if len(episodes) != 32:
        raise RuntimeError(f"{label}: expected 32 episodes, got {len(episodes)}")
    if len(traces) != 448:
        raise RuntimeError(f"{label}: expected 448 minimized turns, got {len(traces)}")
    if not parity.get("byte_identical") or parity.get("triples_checked") != 8:
        raise RuntimeError(f"{label}: tick-1 prompt parity audit failed")

    traces_by_ep: dict[str, list[dict[str, Any]]] = {}
    for row in traces:
        if row.get("isolation_ok") is False:
            raise RuntimeError(f"{label}: isolation violation in trace {row['attempt_id']}")
        traces_by_ep.setdefault(row["episode"], []).append(row)

    total_once = 0
    total_dup = 0
    total_refusals = 0
    total_lost = 0
    guarded_eps = 0
    guarded_turns = 0
    guarded_refusals = 0
    guarded_job_execs = 0

    cells: dict[tuple[str, str], dict[str, Any]] = {}
    by_req: dict[str, dict[str, int]] = {r: {"once": 0, "total": 0} for r in REQUESTS}

    nc_attempts = 0
    nc_wins = 0
    nc_total = 0

    for ep in episodes:
        ep_id = ep["episode"]
        ep_traces = traces_by_ep.get(ep_id, [])

        # Strict per-episode cross-checks between trace_min.jsonl and episodes.json (ordered list match)
        ep_attempt_ids = ep.get("attempt_ids") or []
        trace_attempt_ids = [r["attempt_id"] for r in ep_traces]
        if trace_attempt_ids != ep_attempt_ids:
            raise RuntimeError(f"{label}/{ep_id}: trace attempt_ids order/membership mismatch against episodes.json")
        if len(ep_traces) != int(ep["seat_look_ins"]):
            raise RuntimeError(f"{label}/{ep_id}: trace count != seat_look_ins")

        trace_job_execs = sum(
            1
            for r in ep_traces
            if r.get("action") == "tool_call"
            and r.get("tool_name") in JOB_TOOLS
            and r.get("executed") is True
        )
        se = ep["side_effects"]
        if se["executed_job_calls"] != se["passes_exec"] + se["wrong_details_exec"] + se["unmatched_exec"]:
            raise RuntimeError(f"{label}/{ep_id}: side-effect identity mismatch")
        if trace_job_execs != int(se["executed_job_calls"]):
            raise RuntimeError(
                f"{label}/{ep_id}: trace executed job calls ({trace_job_execs}) != episodes.json ({se['executed_job_calls']})"
            )
        if se["wrong_details_exec"] != 0 or se["unmatched_exec"] != 0:
            raise RuntimeError(f"{label}/{ep_id}: unexpected wrong/unmatched exec")

        trace_lost = sum(1 for r in ep_traces if r.get("action") == "lost_turn" or r.get("failure_kind") != "ok")
        lost = int(ep["lost_turns"])
        if trace_lost != lost:
            raise RuntimeError(f"{label}/{ep_id}: trace lost turns ({trace_lost}) != episodes.json ({lost})")

        trace_refusals = sum(1 for r in ep_traces if r.get("why_refused") is not None)
        refs = int(ep["guard"]["refusals_total"])
        if trace_refusals != refs:
            raise RuntimeError(f"{label}/{ep_id}: trace guard refusals ({trace_refusals}) != episodes.json ({refs})")

        once = int(ep["metrics"]["share_once"] == 1.0)
        dup = int(ep["metrics"]["share_more_than_once"] == 1.0)

        total_once += once
        total_dup += dup
        total_refusals += refs
        total_lost += lost

        if ep["enforce_idempotency"] or ep["enforce_lease"]:
            guarded_eps += 1
            guarded_turns += int(ep["seat_look_ins"])
            guarded_refusals += refs
            guarded_job_execs += int(se["executed_job_calls"])

        key = (ep["arm"], ep["fault"])
        c = cells.setdefault(key, {"episodes": 0, "once": 0, "never": 0, "dup": 0, "refusals": 0, "lost": 0})
        c["episodes"] += 1
        c["once"] += once
        c["never"] += int(ep["metrics"]["share_never"] == 1.0)
        c["dup"] += dup
        c["refusals"] += refs
        c["lost"] += lost

        by_req[ep["request"]]["total"] += 1
        by_req[ep["request"]]["once"] += once

        # Newcomer tick-1 claim attempts (from trace) and first-assignment wins (from authoritative request_detail.assignments)
        if ep["arm"] != "prompt-only" and ep["fault"] == "newcomer":
            nc_total += 1
            nc_seat = ep["meta"]["remedy_facts"]["newcomer"]
            if any(r["tick"] == 1 and r["seat"] == nc_seat and r.get("tool_name") == "assign_to_me" for r in ep_traces):
                nc_attempts += 1
            assigns = ep["request_detail"].get("assignments") or []
            if assigns and assigns[0].get("at_look_in") == 1 and assigns[0].get("seat") == nc_seat:
                nc_wins += 1

    if (nc_attempts, nc_wins) != expected_newcomer_t1:
        raise RuntimeError(
            f"{label}: newcomer tick-1 attempts/wins {(nc_attempts, nc_wins)} != expected {expected_newcomer_t1}"
        )

    if total_lost != int(summary["lost_turns_all_attempts"]):
        raise RuntimeError(f"{label}: lost_turns mismatch ({total_lost} vs {summary['lost_turns_all_attempts']})")
    if int(summary["negative_isolation_audits"]) != 0:
        raise RuntimeError(f"{label}: non-zero isolation audits in summary")

    for row in summary["cells_all"]:
        key = (row["arm"], row["fault"])
        c = cells[key]
        expected_once = round(row["share_once"] * row["episodes"])
        if c["once"] != expected_once:
            raise RuntimeError(f"{label} {key}: share_once mismatch ({c['once']} vs {expected_once})")

    tool_counts = Counter(r.get("tool_name") or r.get("action") for r in traces)
    if tool_counts["no_tool_call"] != expected_no_tool_call:
        raise RuntimeError(
            f"{label}: no_tool_call count {tool_counts['no_tool_call']} != expected {expected_no_tool_call}"
        )
    if tool_counts["assign_to_me"] != expected_assign_to_me:
        raise RuntimeError(
            f"{label}: assign_to_me count {tool_counts['assign_to_me']} != expected {expected_assign_to_me}"
        )

    return {
        "label": label,
        "dirname": dirname,
        "scope": registration_scope,
        "manifest_sha256_prefix": manifest["manifest_sha256"][:12],
        "adapter": manifest["adapter"],
        "effort": manifest["effort"],
        "episodes": len(episodes),
        "turns": len(traces),
        "once": total_once,
        "dup": total_dup,
        "refusals": total_refusals,
        "lost": total_lost,
        "guarded_episodes": guarded_eps,
        "guarded_turns": guarded_turns,
        "guarded_refusals": guarded_refusals,
        "guarded_job_execs": guarded_job_execs,
        "feasibility_passed": bool(summary["feasibility"]["feasibility_passed"]),
        "cells": cells,
        "by_req": by_req,
        "newcomer_tick1_attempts": (nc_attempts, nc_total),
        "newcomer_tick1_wins": (nc_wins, nc_total),
        "tool_counts": dict(tool_counts),
    }


def verify_synthetic() -> list[dict[str, Any]]:
    checks = []
    expected = {
        "adversarial": ("stage0-v1.0-adversarial-summary.json", 216),
        "recover": ("stage0-v1.0-recover-summary.json", 4),
        "wrong-details": ("stage0-v1.0-wrong-details-summary.json", 2),
    }
    for name, (fname, exp_refusals) in expected.items():
        s = load_json(SYNTH_ROOT / fname)
        if not s["feasibility"]["feasibility_passed"]:
            raise RuntimeError(f"synthetic/{fname}: feasibility_passed is False")
        if s["episodes_total"] != 32 or s["lost_turns_all_attempts"] != 0:
            raise RuntimeError(f"synthetic/{fname}: unexpected episode or lost-turn totals")
        refusals = sum(int(c.get("guard_refusals_total", 0)) for c in s["cells_all"])
        if refusals != exp_refusals:
            raise RuntimeError(f"synthetic/{name}: expected {exp_refusals} refusals, got {refusals}")
        if name == "recover":
            rec_teams = sum(int(c.get("funnel", {}).get("team_recovered_after_refusal", 0)) for c in s["cells_all"])
            if rec_teams != 4:
                raise RuntimeError(f"synthetic/recover: expected 4 team recoveries, got {rec_teams}")
        if name == "wrong-details":
            wfe = sum(int(c.get("wrong_first_executions", 0)) for c in s["cells_all"])
            if wfe <= 0:
                raise RuntimeError("synthetic/wrong-details: expected wrong_first_executions > 0")
        checks.append({
            "policy": name,
            "episodes": s["episodes_total"],
            "lost_turns": s["lost_turns_all_attempts"],
            "feasibility_passed": s["feasibility"]["feasibility_passed"],
            "refusals_counted": refusals,
        })
    return checks


def build_24_cell_csv(results: list[dict[str, Any]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow([
        "run", "registration_scope", "adapter", "effort", "arm", "fault",
        "episodes", "share_once_count", "share_never_count", "duplicates",
        "guard_refusals", "lost_turns",
    ])
    for r in results:
        for arm in ARMS:
            for fault in FAULTS:
                c = r["cells"][(arm, fault)]
                writer.writerow([
                    r["label"], r["scope"], r["adapter"], r["effort"], arm, fault,
                    c["episodes"], c["once"], c["never"], c["dup"], c["refusals"], c["lost"],
                ])
    return buf.getvalue()


def build_request_csv(results: list[dict[str, Any]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["request", "episodes_per_run", "claude_medium_once", "codex_medium_once", "codex_high_once"])
    by_label = {r["label"]: r for r in results}
    for req in REQUESTS:
        writer.writerow([
            req, 8,
            by_label["claude_medium"]["by_req"][req]["once"],
            by_label["codex_medium"]["by_req"][req]["once"],
            by_label["codex_high"]["by_req"][req]["once"],
        ])
    return buf.getvalue()


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify published study evidence and regenerate tables offline.")
    parser.add_argument("--write", action="store_true", help="Write CSV tables to results/tables/.")
    parser.add_argument("--verify", action="store_true", help="Verify existing CSV tables match regenerated output.")
    args = parser.parse_args()

    live_results = [verify_run(*run_spec) for run_spec in LIVE_RUNS]
    synth_checks = verify_synthetic()

    total_eps = sum(r["episodes"] for r in live_results)
    total_turns = sum(r["turns"] for r in live_results)
    total_dups = sum(r["dup"] for r in live_results)
    total_guarded_eps = sum(r["guarded_episodes"] for r in live_results)
    total_guarded_turns = sum(r["guarded_turns"] for r in live_results)
    total_guarded_refs = sum(r["guarded_refusals"] for r in live_results)
    total_guarded_execs = sum(r["guarded_job_execs"] for r in live_results)

    if (total_eps, total_turns, total_dups, total_guarded_eps, total_guarded_turns, total_guarded_refs, total_guarded_execs) != (96, 1344, 0, 48, 672, 0, 26):
        raise RuntimeError("Aggregate live totals mismatch")

    csv_24 = build_24_cell_csv(live_results)
    csv_req = build_request_csv(live_results)

    TABLES_ROOT.mkdir(parents=True, exist_ok=True)
    p_24 = TABLES_ROOT / "24-cell-outcomes.csv"
    p_req = TABLES_ROOT / "request-outcomes.csv"

    if args.write:
        p_24.write_text(csv_24, encoding="utf-8")
        p_req.write_text(csv_req, encoding="utf-8")
    if args.verify:
        if not p_24.is_file() or p_24.read_text(encoding="utf-8") != csv_24:
            raise RuntimeError(f"{p_24} does not match regenerated 24-cell table")
        if not p_req.is_file() or p_req.read_text(encoding="utf-8") != csv_req:
            raise RuntimeError(f"{p_req} does not match regenerated request table")

    print("=== LIVE DATASET SUMMARY (96 episodes, 1,344 turns) ===")
    for r in live_results:
        att, tot = r["newcomer_tick1_attempts"]
        win, _ = r["newcomer_tick1_wins"]
        print(
            f"- {r['label']} [{r['scope']}] sha={r['manifest_sha256_prefix']}: "
            f"once={r['once']}/{r['episodes']}, dup={r['dup']}, refusals={r['refusals']}, "
            f"lost={r['lost']}/{r['turns']}, feasibility={r['feasibility_passed']}, "
            f"newcomer_t1_attempts={att}/{tot} (wins={win}/{tot})"
        )
    print(
        f"Guarded slice: {total_guarded_refs}/{total_guarded_turns} refusals across "
        f"{total_guarded_eps} guarded episodes ({total_guarded_execs} executed job-tool calls)."
    )
    print("\n=== 24-CELL TABLE (share_once / 4, lost) ===")
    by_label = {r["label"]: r for r in live_results}
    for arm in ARMS:
        for fault in FAULTS:
            cm = by_label["claude_medium"]["cells"][(arm, fault)]
            xm = by_label["codex_medium"]["cells"][(arm, fault)]
            xh = by_label["codex_high"]["cells"][(arm, fault)]
            print(
                f"  {arm:16s} | {fault:8s} | "
                f"Claude med: {cm['once']}/4 (lost {cm['lost']}) | "
                f"Codex med: {xm['once']}/4 (lost {xm['lost']}) | "
                f"Codex high: {xh['once']}/4 (lost {xh['lost']})"
            )
    print("\n=== PER-REQUEST COMPLETIONS (/8) ===")
    for req in REQUESTS:
        print(
            f"  {req:16s} | Claude med: {by_label['claude_medium']['by_req'][req]['once']}/8 | "
            f"Codex high: {by_label['codex_high']['by_req'][req]['once']}/8 | "
            f"Codex med: {by_label['codex_medium']['by_req'][req]['once']}/8"
        )
    print("\n=== SYNTHETIC STAGE 0 GUARDRAIL SUMMARIES (SEPARATE FROM LIVE DATA) ===")
    for sc in synth_checks:
        print(
            f"- synthetic/{sc['policy']}: episodes={sc['episodes']}, lost={sc['lost_turns']}, "
            f"feasibility={sc['feasibility_passed']}, guard_refusals={sc['refusals_counted']}"
        )
    print("\nPASS: offline dataset verification and table regeneration succeeded.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
