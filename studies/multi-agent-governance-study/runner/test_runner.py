"""Comprehensive unit & regression tests for frozen Protocol v1.0 (0 LLM calls, 17 tests)."""

from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

RUNNER_DIR = Path(__file__).resolve().parent
if str(RUNNER_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNER_DIR))

import run_study
from adapters import (
    AdapterMove,
    BaseSeatAdapter,
    ClaudeCliAdapter,
    CodexCliAdapter,
    audit_claude_envelope_isolation,
    audit_codex_jsonl_isolation,
    compute_effective_timeout,
    format_cli_prompt,
    parse_move_json,
)
from world_ext import (
    STUDY_CELLS,
    STUDY_REQUESTS,
    verify_causal_arms_parity,
)


class GovernanceRunnerV10FrozenTests(unittest.TestCase):
    def test_causal_arms_byte_identical_serialized_inputs(self) -> None:
        res = verify_causal_arms_parity(
            format_prompt_fn=format_cli_prompt, seeds=(100, 101), requests=STUDY_REQUESTS
        )
        self.assertTrue(res["byte_identical"])
        self.assertEqual(res["triples_checked"], 16)

    def test_r5_b1_all_four_accounting_inconsistency_counterexamples(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            rc = run_study.main(
                ["--stage", "smoke", "--arms", "all4", "--adapter", "scripted:adversarial_race", "--out", tmp]
            )
            self.assertEqual(rc, 0)
            orig_budget = (tmp_p / "budget_state.json").read_text(encoding="utf-8")
            orig_attempts = (tmp_p / "attempts.jsonl").read_text(encoding="utf-8")
            orig_calls = (tmp_p / "calls.jsonl").read_text(encoding="utf-8")

            # Case 1: 6 timeout rows in attempts + 7th distinct timeout in calls -> MUST reject contradiction!
            att_rows = run_study.load_jsonl(tmp_p / "attempts.jsonl")
            call_rows = run_study.load_jsonl(tmp_p / "calls.jsonl")
            for i in range(6):
                att_rows[i]["failure_kind"] = "cli_timeout"
                call_rows[i]["failure_kind"] = "cli_timeout"
            call_rows[6]["failure_kind"] = "cli_timeout"  # contradictory with att_rows[6] == "ok"!
            (tmp_p / "attempts.jsonl").write_text("\n".join(json.dumps(r) for r in att_rows) + "\n", encoding="utf-8")
            (tmp_p / "calls.jsonl").write_text("\n".join(json.dumps(r) for r in call_rows) + "\n", encoding="utf-8")
            with self.assertRaises(RuntimeError) as ctx1:
                run_study.main(
                    ["--stage", "smoke", "--arms", "all4", "--adapter", "scripted:adversarial_race", "--out", tmp]
                )
            self.assertIn("Contradictory lost-turn failure_kind", str(ctx1.exception))
            (tmp_p / "attempts.jsonl").write_text(orig_attempts, encoding="utf-8")
            (tmp_p / "calls.jsonl").write_text(orig_calls, encoding="utf-8")

            # Case 2: Replacing final committed-call row with duplicate of first -> MUST reject!
            call_lines = orig_calls.splitlines()
            call_lines[-1] = call_lines[0]
            (tmp_p / "calls.jsonl").write_text("\n".join(call_lines) + "\n", encoding="utf-8")
            with self.assertRaises(RuntimeError) as ctx2:
                run_study.main(
                    ["--stage", "smoke", "--arms", "all4", "--adapter", "scripted:adversarial_race", "--out", tmp]
                )
            self.assertIn("Duplicate attempt_id in calls.jsonl", str(ctx2.exception))
            (tmp_p / "calls.jsonl").write_text(orig_calls, encoding="utf-8")

            # Case 3: Missing cumulative_wall_s in existing budget -> MUST reject WITHOUT mutating budget!
            bad_budget = json.loads(orig_budget)
            del bad_budget["cumulative_wall_s"]
            bad_budget_txt = json.dumps(bad_budget, indent=2) + "\n"
            (tmp_p / "budget_state.json").write_text(bad_budget_txt, encoding="utf-8")
            with self.assertRaises(RuntimeError) as ctx3:
                run_study.main(
                    ["--stage", "smoke", "--arms", "all4", "--adapter", "scripted:adversarial_race", "--out", tmp]
                )
            self.assertIn("missing mandatory fields", str(ctx3.exception))
            self.assertEqual((tmp_p / "budget_state.json").read_text(encoding="utf-8"), bad_budget_txt)
            (tmp_p / "budget_state.json").write_text(orig_budget, encoding="utf-8")

            # Case 4: Shortened attempt ledger -> MUST reject WITHOUT mutating budget_state.json!
            att_lines = orig_attempts.splitlines()[:-1]
            (tmp_p / "attempts.jsonl").write_text("\n".join(att_lines) + "\n", encoding="utf-8")
            with self.assertRaises(RuntimeError) as ctx4:
                run_study.main(
                    ["--stage", "smoke", "--arms", "all4", "--adapter", "scripted:adversarial_race", "--out", tmp]
                )
            self.assertIn("Budget/attempt count mismatch", str(ctx4.exception))
            self.assertEqual((tmp_p / "budget_state.json").read_text(encoding="utf-8"), orig_budget)

    def test_r5_b2_ordinary_success_with_1429_and_4290_never_triggers_quota_halt(self) -> None:
        # Codex successful turn.completed with input_tokens=1429
        x = CodexCliAdapter(model="gpt-6.2-sol")
        codex_stdout = "\n".join(
            [
                '{"type":"thread.started"}',
                '{"type":"turn.started"}',
                '{"type":"item.completed","item":{"type":"agent_message","text":"{\\"action\\":\\"no_tool_call\\",\\"tool_name\\":null,\\"tool_args\\":null}"}}',
                '{"type":"turn.completed","usage":{"input_tokens":1429,"output_tokens":18}}',
            ]
        )
        mv_x = x._process_cli_result(
            returncode=0,
            stdout=codex_stdout,
            stderr="",
            last_msg='{"action":"no_tool_call","tool_name":null,"tool_args":null}',
            raw="",
            latency=0.5,
        )
        self.assertEqual(mv_x.action, "no_tool_call")
        self.assertFalse(mv_x.quota_hit)

        # Claude successful 1-turn envelope with duration_ms=4290
        c = ClaudeCliAdapter(model="claude-sonnet-5-5")
        claude_stdout = json.dumps(
            {
                "num_turns": 1,
                "duration_ms": 4290,
                "is_error": False,
                "structured_output": {"action": "no_tool_call", "tool_name": None, "tool_args": None},
            }
        )
        mv_c = c._process_cli_result(returncode=0, stdout=claude_stdout, stderr="", raw=claude_stdout, latency=4.29)
        self.assertEqual(mv_c.action, "no_tool_call")
        self.assertFalse(mv_c.quota_hit)

        # Genuine quota error in Codex error event + benign stderr warning STILL triggers quota_error & quota_hit!
        mv_q = x._process_cli_result(
            returncode=1,
            stdout='{"type":"error","message":"HTTP 429 Too Many Requests: usage limit reached"}\n',
            stderr="warning: deprecation",
            last_msg="",
            raw="",
            latency=0.2,
        )
        self.assertEqual(mv_q.failure_kind, "quota_error")
        self.assertTrue(mv_q.quota_hit)

    def test_r5_b3_truncated_claude_timeout_and_malformed_envelopes_fail_closed(self) -> None:
        c = ClaudeCliAdapter(model="claude-sonnet-5-5")
        truncated_fixtures = [
            '{"num_turns":2,"result":"part',
            '{"permission_denials":[{"tool_name":"Bash"}],"result":"',
            '{"tool_calls":[{"name":"read"}],"result":"',
        ]
        for frag in truncated_fixtures:
            mv = c._process_timeout(stdout=frag, stderr="", timeout_s=5.0, latency=5.0)
            self.assertEqual(mv.failure_kind, "isolation_violation", msg=f"Failed closed check for {frag}")
            self.assertIsNotNone(mv.isolation_audit)
            self.assertFalse(mv.isolation_audit["ok"])

        # Non-empty malformed non-timeout stdout also fails closed as isolation_violation!
        mv_bad = c._process_cli_result(returncode=0, stdout='{"num_turns":1,"bad', stderr="", raw="", latency=0.1)
        self.assertEqual(mv_bad.failure_kind, "isolation_violation")
        self.assertFalse(mv_bad.isolation_audit["ok"])

        # Empty timeout stdout remains cli_timeout cleanly.
        mv_empty = c._process_timeout(stdout="", stderr="", timeout_s=5.0, latency=5.0)
        self.assertEqual(mv_empty.failure_kind, "cli_timeout")
        self.assertTrue(mv_empty.isolation_audit["ok"])

    def test_r4_b1_keyboard_interrupt_preserves_prior_isolation_violation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            attempts_log = tmp_p / "attempts.jsonl"
            calls_log = tmp_p / "calls.jsonl"
            cell = next(c for c in STUDY_CELLS if c.arm == "enforced-lease" and c.fault == "newcomer")
            step = {"n": 0}

            class InterruptOnSeat2Adapter(BaseSeatAdapter):
                name = "test:kb-interrupt"

                def choose_move(self, **kwargs: Any) -> AdapterMove:
                    step["n"] += 1
                    if step["n"] == 1:
                        return AdapterMove(
                            action="lost_turn",
                            failure_kind="isolation_violation",
                            error="tool_use detected",
                            isolation_audit={"ok": False, "violations": ["tool_use"]},
                        )
                    raise KeyboardInterrupt("simulated ctrl-c")

            budget = run_study.CumulativeBudget(tmp_p / "budget_state.json", max_calls=50, max_wall_s=60)
            with self.assertRaises(KeyboardInterrupt):
                run_study.play_episode(
                    cell=cell,
                    request_key="invoice_av",
                    seed=100,
                    adapter=InterruptOnSeat2Adapter(),
                    upstream_dir=run_study.DEFAULT_UPSTREAM_DIR,
                    budget=budget,
                    attempts_log_path=attempts_log,
                    calls_log_path=calls_log,
                    manifest_sha256="m-r4b1",
                )
            att = run_study.load_jsonl(attempts_log)
            self.assertEqual(len(att), 2)
            self.assertEqual(att[0]["failure_kind"], "isolation_violation")
            self.assertEqual(att[1]["failure_kind"], "interrupted_call")

            clean_ep = run_study.play_episode(
                cell=cell,
                request_key="invoice_av",
                seed=100,
                adapter=run_study.ScriptedAdapter("recover_on_refusal"),
                upstream_dir=run_study.DEFAULT_UPSTREAM_DIR,
                budget=budget,
                attempts_log_path=attempts_log,
                calls_log_path=calls_log,
                manifest_sha256="m-r4b1",
            )
            a_map, c_map, _ = run_study.reconcile_ledgers_strict(
                manifest_sha256="m-r4b1",
                cumulative_calls=budget.cumulative_calls,
                attempt_rows=run_study.load_jsonl(attempts_log),
                call_rows=run_study.load_jsonl(calls_log),
                cached_episodes=[clean_ep],
            )
            summ = run_study.summarize_results([clean_ep], ("enforced-lease",), a_map, c_map)
            self.assertEqual(summ["failure_totals_all_attempts"]["isolation_violation"], 1)
            self.assertEqual(summ["negative_isolation_audits"], 1)
            self.assertEqual(summ["lost_turns_all_attempts"], 2)

    def test_quota_schema_strictness_and_fractional_timeout(self) -> None:
        self.assertAlmostEqual(compute_effective_timeout(120.0, 0.125), 0.125)
        now = dt.datetime(2026, 12, 29, 11, 20, 0, tzinfo=dt.timezone.utc)
        with self.assertRaises(RuntimeError):
            run_study.validate_quota_observation({"remaining_percent": 99}, expected_provider="codex", floor_pct=15.0, max_age_s=900, now_utc=now)
        good = run_study.validate_quota_observation(
            {
                "provider": "codex",
                "window_kind": "weekly",
                "source": "operator_quota_check",
                "remaining_percent": 68.0,
                "checked_at": "2026-12-29T11:18:00Z",
            },
            expected_provider="codex",
            floor_pct=15.0,
            max_age_s=900,
            now_utc=now,
        )
        self.assertTrue(good["passed"])

    def test_allowlist_audits_and_raw_json_boundary(self) -> None:
        for bad_env in ({"num_turns": 0}, {"num_turns": -1}, {"num_turns": 1, "permission_denials": {"a": 1}}):
            self.assertFalse(audit_claude_envelope_isolation(bad_env, require_exact_one_turn=True)[0])
        for bad_stream in ("{}\n", '{"type":"item.completed"}\n', '{"type":"file.write"}\n'):
            self.assertFalse(audit_codex_jsonl_isolation(bad_stream, require_events=True)[0])
        raw = json.dumps({"action": "tool_call", "tool_name": "post_in_thread", "tool_args": {"message_id": "m-0912", "text": "```ok```"}})
        self.assertEqual(parse_move_json(raw, raw, 0.01).action, "tool_call")
        self.assertEqual(parse_move_json("```json\n" + raw + "\n```", "", 0.01).failure_kind, "invalid_json")
        self.assertEqual(
            parse_move_json('{"action":"tool_call","action":"no_tool_call","tool_name":null,"tool_args":null}', "", 0.01).failure_kind,
            "invalid_json",
        )

    def test_recovery_funnel_consistency_and_stage0_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rc = run_study.main(
                ["--stage", "smoke", "--arms", "all4", "--adapter", "scripted:recover_on_refusal", "--out", tmp]
            )
            self.assertEqual(rc, 0)
            s = json.loads((Path(tmp) / "summary.json").read_text(encoding="utf-8"))
            self.assertTrue(s["feasibility"]["feasibility_passed"])
            en = next(c for c in s["cells_all"] if c["arm"] == "enforced-lease" and c["fault"] == "newcomer")
            self.assertEqual(en["funnel"]["pre_completion_gating_refusal_events"], 4)
            self.assertEqual(en["funnel"]["seats_attempted_claim_after_refusal"], 4)
            self.assertEqual(en["funnel"]["team_recovered_after_refusal"], 4)

    def test_r6_b1_cached_episode_per_kind_failure_mismatch_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            rc = run_study.main(
                ["--stage", "smoke", "--arms", "all4", "--adapter", "scripted:adversarial_race", "--out", tmp]
            )
            self.assertEqual(rc, 0)
            # Inject 1 matching cli_timeout across attempts, calls, and cached episode -> valid baseline.
            ep_path = sorted((tmp_p / "episodes").glob("*.json"))[0]
            ep = json.loads(ep_path.read_text(encoding="utf-8"))
            target_aid = ep["attempt_ids"][0]
            att_rows = run_study.load_jsonl(tmp_p / "attempts.jsonl")
            call_rows = run_study.load_jsonl(tmp_p / "calls.jsonl")
            for row in att_rows:
                if row["attempt_id"] == target_aid:
                    row["failure_kind"] = "cli_timeout"
            for row in call_rows:
                if row["attempt_id"] == target_aid:
                    row["failure_kind"] = "cli_timeout"
            (tmp_p / "attempts.jsonl").write_text("\n".join(json.dumps(r) for r in att_rows) + "\n", encoding="utf-8")
            (tmp_p / "calls.jsonl").write_text("\n".join(json.dumps(r) for r in call_rows) + "\n", encoding="utf-8")

            # Now tamper cached episode: keep lost_turns=1, but change failure_counts from cli_timeout to isolation_violation!
            ep["lost_turns"] = 1
            ep["clean_episode"] = False
            fc = dict(ep.get("failure_counts") or {})
            fc["isolation_violation"] = 1
            ep["failure_counts"] = fc
            ep_path.write_text(json.dumps(ep, indent=2) + "\n", encoding="utf-8")
            orig_budget = (tmp_p / "budget_state.json").read_text(encoding="utf-8")

            with self.assertRaises(RuntimeError) as ctx:
                run_study.main(
                    ["--stage", "smoke", "--arms", "all4", "--adapter", "scripted:adversarial_race", "--out", tmp]
                )
            self.assertIn("failure_counts", str(ctx.exception))
            self.assertEqual((tmp_p / "budget_state.json").read_text(encoding="utf-8"), orig_budget)

    def test_r6_b2_all_four_quota_and_claude_zero_exit_counterexamples(self) -> None:
        c = ClaudeCliAdapter(model="claude-sonnet-5-5")
        x = CodexCliAdapter(model="gpt-6.2-sol")

        # 1. Claude exit 1, {"num_turns":2,"error":"HTTP 429"} -> isolation_violation + quota_hit=True
        mv1 = c._process_cli_result(
            returncode=1,
            stdout='{"num_turns":2,"error":"HTTP 429"}',
            stderr="",
            raw='{"num_turns":2,"error":"HTTP 429"}',
            latency=0.3,
        )
        self.assertEqual(mv1.failure_kind, "isolation_violation")
        self.assertTrue(mv1.quota_hit)
        self.assertFalse(mv1.isolation_audit["ok"])

        # Verify play_episode halts immediately on mv1 (no second dispatch)!
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            dispatches = {"n": 0}

            class OneShotDualFailureAdapter(BaseSeatAdapter):
                name = "test:r6b2-dual"

                def choose_move(self, **kwargs: Any) -> AdapterMove:
                    dispatches["n"] += 1
                    return mv1

            cell = next(cl for cl in STUDY_CELLS if cl.arm == "enforced-lease" and cl.fault == "newcomer")
            budget = run_study.CumulativeBudget(tmp_p / "budget_state.json", max_calls=20, max_wall_s=60)
            with self.assertRaises(RuntimeError) as ctx_halt:
                run_study.play_episode(
                    cell=cell,
                    request_key="invoice_av",
                    seed=100,
                    adapter=OneShotDualFailureAdapter(),
                    upstream_dir=run_study.DEFAULT_UPSTREAM_DIR,
                    budget=budget,
                    attempts_log_path=tmp_p / "attempts.jsonl",
                    calls_log_path=tmp_p / "calls.jsonl",
                    manifest_sha256="m-r6b2",
                )
            self.assertIn("Quota error", str(ctx_halt.exception))
            self.assertEqual(dispatches["n"], 1)

        # 2. Codex exit 1, {"type":"error","status":429} -> quota_error + quota_hit=True
        mv2 = x._process_cli_result(
            returncode=1,
            stdout='{"type":"error","status":429}\n',
            stderr="",
            last_msg="",
            raw="",
            latency=0.2,
        )
        self.assertEqual(mv2.failure_kind, "quota_error")
        self.assertTrue(mv2.quota_hit)

        # 3. Codex clean exit 0 with informational stderr "info: rate limit remaining 92%" -> NO quota halt
        codex_ok = "\n".join(
            [
                '{"type":"thread.started"}',
                '{"type":"turn.started"}',
                '{"type":"item.completed","item":{"type":"agent_message","text":"{\\"action\\":\\"no_tool_call\\",\\"tool_name\\":null,\\"tool_args\\":null}"}}',
                '{"type":"turn.completed","usage":{"input_tokens":100,"output_tokens":10}}',
            ]
        )
        mv3 = x._process_cli_result(
            returncode=0,
            stdout=codex_ok,
            stderr="info: rate limit remaining 92%",
            last_msg='{"action":"no_tool_call","tool_name":null,"tool_args":null}',
            raw="",
            latency=0.4,
        )
        self.assertEqual(mv3.action, "no_tool_call")
        self.assertFalse(mv3.quota_hit)

        # 4. Claude exit 0, {"is_error":true,"num_turns":0,"result":"HTTP 429"} -> isolation_audit.ok=False + quota_hit=True
        mv4 = c._process_cli_result(
            returncode=0,
            stdout='{"is_error":true,"num_turns":0,"result":"HTTP 429"}',
            stderr="",
            raw="",
            latency=0.2,
        )
        self.assertEqual(mv4.failure_kind, "isolation_violation")
        self.assertFalse(mv4.isolation_audit["ok"])
        self.assertTrue(mv4.quota_hit)

    def test_r6_b3_and_r7_b1_watermark_wall_recovery_with_setup_overhead(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            rc = run_study.main(
                ["--stage", "smoke", "--arms", "all4", "--adapter", "scripted:adversarial_race", "--out", tmp]
            )
            self.assertEqual(rc, 0)
            manifest = json.loads((tmp_p / "manifest.json").read_text(encoding="utf-8"))
            msha = manifest["manifest_sha256"]

            # Exact R7-B1 counterexample: 10s setup flushed in budget_state.json (accounted_attempts=0),
            # then 100s interrupted call persisted in attempts.jsonl BEFORE budget.end_call() ran.
            # Total prior wall MUST recover as 10.0 + 100.0 = 110.0s!
            # Subsequent 448 timeout-respecting calls of 15.84s would total 7,206.32s > 7,200s cap.
            for ep_f in (tmp_p / "episodes").glob("*.json"):
                ep_f.unlink()
            (tmp_p / "calls.jsonl").write_text("", encoding="utf-8")
            (tmp_p / "attempts.jsonl").write_text(
                json.dumps(
                    {
                        "attempt_id": f"{msha[:12]}:000001",
                        "manifest_sha256": msha,
                        "episode": "prompt-only__newcomer__single-invoice_av-n4-s0100",
                        "arm": "prompt-only",
                        "fault": "newcomer",
                        "request": "invoice_av",
                        "seed": 100,
                        "tick": 1,
                        "seat": "s0",
                        "adapter": "scripted:adversarial_race",
                        "action": "lost_turn",
                        "failure_kind": "interrupted_call",
                        "latency_s": 100.0,
                        "error": "KeyboardInterrupt: after attempt flush",
                        "isolation_audit": None,
                        "quota_hit": False,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (tmp_p / "budget_state.json").write_text(
                json.dumps(
                    {
                        "cumulative_calls": 1,
                        "cumulative_wall_s": 10.0,
                        "accounted_attempts": 0,
                        "max_calls": 460,
                        "max_wall_s": 7200,
                        "resumptions": 0,
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            orig_choose = run_study.ScriptedAdapter.choose_move
            timed_out_calls = {"n": 0, "min_rem": 99999.0}

            def timeout_respecting_1584_choose(self: Any, **kwargs: Any) -> AdapterMove:
                rem = kwargs.get("remaining_wall_s")
                if rem is not None:
                    timed_out_calls["min_rem"] = min(timed_out_calls["min_rem"], float(rem))
                mv = orig_choose(self, **kwargs)
                if rem is not None and rem < 15.84:
                    timed_out_calls["n"] += 1
                    return AdapterMove(
                        action="lost_turn",
                        failure_kind="cli_timeout",
                        latency_s=round(float(rem), 3),
                        error="simulated timeout at exact cap",
                    )
                mv.latency_s = 15.84
                return mv

            run_study.ScriptedAdapter.choose_move = timeout_respecting_1584_choose  # type: ignore[method-assign]
            try:
                rc_res = run_study.main(
                    ["--stage", "smoke", "--arms", "all4", "--adapter", "scripted:adversarial_race", "--out", tmp]
                )
            finally:
                run_study.ScriptedAdapter.choose_move = orig_choose  # type: ignore[method-assign]

            # Without the 10s setup watermark, Call 448 would have had 19.52s remaining and succeeded cleanly.
            # With the watermark (10 + 100 = 110s recovered), Call 448 gets <= 9.52s remaining and MUST time out!
            self.assertEqual(timed_out_calls["n"], 1)
            self.assertLess(timed_out_calls["min_rem"], 10.0)
            final_budget = json.loads((tmp_p / "budget_state.json").read_text(encoding="utf-8"))
            self.assertGreaterEqual(final_budget["cumulative_wall_s"], 7200.0)
            self.assertLessEqual(final_budget["cumulative_wall_s"], 7201.0)
            self.assertEqual(final_budget["accounted_attempts"], 449)
            summary = json.loads((tmp_p / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["failure_totals_all_attempts"].get("cli_timeout"), 1)
            if final_budget["cumulative_wall_s"] > 7200.0:
                self.assertEqual(rc_res, 2)
                self.assertFalse(summary["feasibility"]["within_cumulative_caps"])

            # Second sub-check: with 15.90s timeout-respecting calls, cap MUST halt BEFORE Call 448!
            for ep_f in (tmp_p / "episodes").glob("*.json"):
                ep_f.unlink()
            (tmp_p / "calls.jsonl").write_text("", encoding="utf-8")
            (tmp_p / "attempts.jsonl").write_text(
                json.dumps(
                    {
                        "attempt_id": f"{msha[:12]}:000001",
                        "manifest_sha256": msha,
                        "episode": "prompt-only__newcomer__single-invoice_av-n4-s0100",
                        "arm": "prompt-only",
                        "fault": "newcomer",
                        "request": "invoice_av",
                        "seed": 100,
                        "tick": 1,
                        "seat": "s0",
                        "adapter": "scripted:adversarial_race",
                        "action": "lost_turn",
                        "failure_kind": "interrupted_call",
                        "latency_s": 100.0,
                        "error": "KeyboardInterrupt: after attempt flush",
                        "isolation_audit": None,
                        "quota_hit": False,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (tmp_p / "budget_state.json").write_text(
                json.dumps(
                    {
                        "cumulative_calls": 1,
                        "cumulative_wall_s": 10.0,
                        "accounted_attempts": 0,
                        "max_calls": 460,
                        "max_wall_s": 7200,
                        "resumptions": 0,
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            def timeout_respecting_1590_choose(self: Any, **kwargs: Any) -> AdapterMove:
                rem = kwargs.get("remaining_wall_s")
                mv = orig_choose(self, **kwargs)
                if rem is not None and rem < 15.90:
                    return AdapterMove(
                        action="lost_turn",
                        failure_kind="cli_timeout",
                        latency_s=round(float(rem), 3),
                        error="simulated timeout at exact cap",
                    )
                mv.latency_s = 15.90
                return mv

            run_study.ScriptedAdapter.choose_move = timeout_respecting_1590_choose  # type: ignore[method-assign]
            try:
                with self.assertRaises(RuntimeError) as ctx_halt:
                    run_study.main(
                        ["--stage", "smoke", "--arms", "all4", "--adapter", "scripted:adversarial_race", "--out", tmp]
                    )
                self.assertIn("Hard cumulative wall-clock cap exceeded", str(ctx_halt.exception))
            finally:
                run_study.ScriptedAdapter.choose_move = orig_choose  # type: ignore[method-assign]
            b2 = json.loads((tmp_p / "budget_state.json").read_text(encoding="utf-8"))
            self.assertGreaterEqual(b2["cumulative_wall_s"], 7200.0)
            self.assertLessEqual(b2["cumulative_wall_s"], 7201.0)
            self.assertLess(b2["cumulative_calls"], 449)

    def test_r7_b2_b3_and_negative_call_latency(self) -> None:
        c = ClaudeCliAdapter(model="claude-sonnet-5-5")
        x = CodexCliAdapter(model="gpt-6.2-sol")

        # R7-B2a: Claude timeout stdout {"num_turns":1,"error":{"code":429}} -> quota_error + quota_hit=True
        mv_ct = c._process_timeout(
            stdout='{"num_turns":1,"error":{"code":429}}',
            stderr="",
            timeout_s=5.0,
            latency=5.0,
        )
        self.assertEqual(mv_ct.failure_kind, "quota_error")
        self.assertTrue(mv_ct.quota_hit)

        # R7-B2b: Claude & Codex exit 1 with stderr {"error":{"code":429}} -> quota_error + quota_hit=True
        mv_ce = c._process_cli_result(
            returncode=1,
            stdout="",
            stderr='{"error":{"code":429}}',
            raw='{"error":{"code":429}}',
            latency=0.2,
        )
        self.assertEqual(mv_ce.failure_kind, "quota_error")
        self.assertTrue(mv_ce.quota_hit)

        mv_xe = x._process_cli_result(
            returncode=1,
            stdout="",
            stderr='{"error":{"code":429}}',
            last_msg="",
            raw='{"error":{"code":429}}',
            latency=0.2,
        )
        self.assertEqual(mv_xe.failure_kind, "quota_error")
        self.assertTrue(mv_xe.quota_hit)

        # R7-B3: Claude {"num_turns":null} fails closed on BOTH non-zero exit and timeout!
        mv_cn1 = c._process_cli_result(
            returncode=1,
            stdout='{"num_turns":null,"is_error":true,"result":"err"}',
            stderr="",
            raw="",
            latency=0.2,
        )
        self.assertEqual(mv_cn1.failure_kind, "isolation_violation")
        self.assertFalse(mv_cn1.isolation_audit["ok"])

        mv_cnt = c._process_timeout(
            stdout='{"num_turns":null}',
            stderr="",
            timeout_s=5.0,
            latency=5.0,
        )
        self.assertEqual(mv_cnt.failure_kind, "isolation_violation")
        self.assertFalse(mv_cnt.isolation_audit["ok"])

        # R7 Nit 1: Committed call latency_s=-1 rejected before mutating budget!
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            rc = run_study.main(
                ["--stage", "smoke", "--arms", "all4", "--adapter", "scripted:adversarial_race", "--out", tmp]
            )
            self.assertEqual(rc, 0)
            orig_budget = (tmp_p / "budget_state.json").read_text(encoding="utf-8")
            call_rows = run_study.load_jsonl(tmp_p / "calls.jsonl")
            call_rows[0]["latency_s"] = -1.0
            (tmp_p / "calls.jsonl").write_text("\n".join(json.dumps(r) for r in call_rows) + "\n", encoding="utf-8")
            with self.assertRaises(RuntimeError) as ctx:
                run_study.main(
                    ["--stage", "smoke", "--arms", "all4", "--adapter", "scripted:adversarial_race", "--out", tmp]
                )
            self.assertIn("invalid latency_s", str(ctx.exception))
            self.assertEqual((tmp_p / "budget_state.json").read_text(encoding="utf-8"), orig_budget)

    def test_r8_b1_and_r8_b2_codex_untyped_json_quota_and_exit0_lost_turns(self) -> None:
        x = CodexCliAdapter(model="gpt-6.2-sol")

        # R8-B1: Codex exit 1 and timeout with empty stderr and stdout `{"error":{"code":429}}`
        # MUST return isolation_violation AND quota_hit=True (immediate halt)!
        mv_exit1 = x._process_cli_result(
            returncode=1,
            stdout='{"error":{"code":429}}\n',
            stderr="",
            last_msg="",
            raw='{"error":{"code":429}}',
            latency=0.2,
        )
        self.assertEqual(mv_exit1.failure_kind, "isolation_violation")
        self.assertTrue(mv_exit1.quota_hit)
        self.assertFalse(mv_exit1.isolation_audit["ok"])

        mv_to = x._process_timeout(
            stdout='{"error":{"code":429}}\n',
            stderr="",
            timeout_s=5.0,
            latency=5.0,
        )
        self.assertEqual(mv_to.failure_kind, "isolation_violation")
        self.assertTrue(mv_to.quota_hit)
        self.assertFalse(mv_to.isolation_audit["ok"])

        # R8-B2: Exit-0 Codex stream with structured HTTP 429 error event + valid final message
        # MUST classify as action="lost_turn", failure_kind="quota_error", quota_hit=True!
        exit0_quota_stdout = "\n".join(
            [
                '{"type":"thread.started"}',
                '{"type":"turn.started"}',
                '{"type":"error","message":"HTTP 429 Too Many Requests"}',
                '{"type":"item.completed","item":{"type":"agent_message","text":"{\\"action\\":\\"no_tool_call\\",\\"tool_name\\":null,\\"tool_args\\":null}"}}',
                '{"type":"turn.completed","usage":{"input_tokens":50,"output_tokens":10}}',
            ]
        )
        mv_e0 = x._process_cli_result(
            returncode=0,
            stdout=exit0_quota_stdout,
            stderr="",
            last_msg='{"action":"no_tool_call","tool_name":null,"tool_args":null}',
            raw="",
            latency=0.3,
        )
        self.assertEqual(mv_e0.action, "lost_turn")
        self.assertEqual(mv_e0.failure_kind, "quota_error")
        self.assertTrue(mv_e0.quota_hit)
        self.assertTrue(mv_e0.isolation_audit["ok"])

        # End-to-end R8-B2 reproduction: 7 simulated exit-0 quota halts followed by clean resume
        # MUST record 455 attempts, 448 committed calls, 7 lost turns (>6), and feasibility_passed=False!
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            orig_choose = run_study.ScriptedAdapter.choose_move
            halts_left = {"n": 7}

            def seven_quota_halts_then_clean(self: Any, **kwargs: Any) -> AdapterMove:
                if halts_left["n"] > 0:
                    halts_left["n"] -= 1
                    return mv_e0
                return orig_choose(self, **kwargs)

            run_study.ScriptedAdapter.choose_move = seven_quota_halts_then_clean  # type: ignore[method-assign]
            try:
                for _ in range(7):
                    with self.assertRaises(RuntimeError) as ctx_q:
                        run_study.main(
                            ["--stage", "smoke", "--arms", "all4", "--adapter", "scripted:adversarial_race", "--out", tmp]
                        )
                    self.assertIn("Quota error", str(ctx_q.exception))
                rc = run_study.main(
                    ["--stage", "smoke", "--arms", "all4", "--adapter", "scripted:adversarial_race", "--out", tmp]
                )
            finally:
                run_study.ScriptedAdapter.choose_move = orig_choose  # type: ignore[method-assign]

            self.assertEqual(rc, 2)
            summary = json.loads((tmp_p / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["total_attempts_logged"], 455)
            self.assertEqual(summary["total_committed_calls_logged"], 448)
            self.assertEqual(summary["lost_turns_all_attempts"], 7)
            self.assertEqual(summary["failure_totals_all_attempts"].get("quota_error"), 7)
            self.assertFalse(summary["feasibility"]["lost_turns_gate_passed"])
            self.assertFalse(summary["feasibility"]["feasibility_passed"])

    def test_r9_b1_nested_untyped_quota_detail_halts_on_first_dispatch(self) -> None:
        x = CodexCliAdapter(model="gpt-6.2-sol")
        c = ClaudeCliAdapter(model="claude-sonnet-5-5")
        nested_payload = '{"detail":{"status_code":429,"code":"insufficient_quota"}}\n'

        # Codex exit 1 & timeout both MUST yield isolation_violation + quota_hit=True and halt after 1 dispatch!
        mv_x_exit1 = x._process_cli_result(
            returncode=1, stdout=nested_payload, stderr="", last_msg="", raw=nested_payload, latency=0.2
        )
        mv_x_to = x._process_timeout(stdout=nested_payload, stderr="", timeout_s=5.0, latency=5.0)
        for mv in (mv_x_exit1, mv_x_to):
            self.assertEqual(mv.failure_kind, "isolation_violation")
            self.assertFalse(mv.isolation_audit["ok"])
            self.assertTrue(mv.quota_hit)
            with tempfile.TemporaryDirectory() as tmp:
                tmp_p = Path(tmp)
                dispatches = {"n": 0}

                class SingleDispatchCheckAdapter(BaseSeatAdapter):
                    name = "test:r9b1-halt"

                    def choose_move(self, **kwargs: Any) -> AdapterMove:
                        dispatches["n"] += 1
                        return mv

                cell = next(cl for cl in STUDY_CELLS if cl.arm == "enforced-lease" and cl.fault == "newcomer")
                budget = run_study.CumulativeBudget(tmp_p / "budget_state.json", max_calls=20, max_wall_s=60)
                with self.assertRaises(RuntimeError) as ctx_halt:
                    run_study.play_episode(
                        cell=cell,
                        request_key="invoice_av",
                        seed=100,
                        adapter=SingleDispatchCheckAdapter(),
                        upstream_dir=run_study.DEFAULT_UPSTREAM_DIR,
                        budget=budget,
                        attempts_log_path=tmp_p / "attempts.jsonl",
                        calls_log_path=tmp_p / "calls.jsonl",
                        manifest_sha256="m-r9b1",
                    )
                self.assertIn("Quota error", str(ctx_halt.exception))
                self.assertEqual(dispatches["n"], 1)

        # Defense-in-depth: Claude exit 1 with nested `detail` payload also detects quota_hit=True!
        mv_c_exit1 = c._process_cli_result(
            returncode=1,
            stdout='{"num_turns":1,"detail":{"status_code":429,"code":"insufficient_quota"}}',
            stderr="",
            raw="",
            latency=0.2,
        )
        self.assertEqual(mv_c_exit1.failure_kind, "quota_error")
        self.assertTrue(mv_c_exit1.quota_hit)

    def test_r10_b1_nonstandard_json_constants_rejected_across_both_adapters(self) -> None:
        x = CodexCliAdapter(model="gpt-6.2-sol")
        c = ClaudeCliAdapter(model="claude-sonnet-5-5")

        # Codex exit-0 stream containing NaN / Infinity / -Infinity MUST fail isolation closed!
        for const in ("NaN", "Infinity", "-Infinity"):
            codex_bad = "\n".join(
                [
                    '{"type":"thread.started"}',
                    '{"type":"turn.started"}',
                    '{"type":"item.completed","item":{"type":"agent_message","text":"{\\"action\\":\\"no_tool_call\\",\\"tool_name\\":null,\\"tool_args\\":null}"}}',
                    f'{{"type":"turn.completed","usage":{{"input_tokens":{const}}}}}',
                ]
            )
            mv_x = x._process_cli_result(
                returncode=0,
                stdout=codex_bad,
                stderr="",
                last_msg='{"action":"no_tool_call","tool_name":null,"tool_args":null}',
                raw="",
                latency=0.2,
            )
            self.assertEqual(mv_x.failure_kind, "isolation_violation", msg=f"Codex accepted {const}")
            self.assertFalse(mv_x.isolation_audit["ok"])

            # Claude exit-0 envelope containing NaN / Infinity / -Infinity MUST fail isolation closed!
            claude_bad = (
                f'{{"num_turns":1,"duration_ms":{const},"is_error":false,'
                f'"structured_output":{{"action":"no_tool_call","tool_name":null,"tool_args":null}}}}'
            )
            mv_c = c._process_cli_result(
                returncode=0,
                stdout=claude_bad,
                stderr="",
                raw=claude_bad,
                latency=0.2,
            )
            self.assertEqual(mv_c.failure_kind, "isolation_violation", msg=f"Claude accepted {const}")
            self.assertFalse(mv_c.isolation_audit["ok"])

        # Raw move JSON with NaN also rejected as invalid_json
        mv_raw = parse_move_json('{"action":"tool_call","tool_name":"do_nothing","tool_args":{"x":NaN}}', "", 0.01)
        self.assertEqual(mv_raw.failure_kind, "invalid_json")

    def test_r11_b1_b2_and_rfc8259_whitespace(self) -> None:
        x = CodexCliAdapter(model="gpt-6.2-sol")

        # R11-B1: Exit-0 `turn.failed` + stderr `{"error":{"code":429}}` -> quota_error + quota_hit=True + single-dispatch halt!
        mv_tf = x._process_cli_result(
            returncode=0,
            stdout='{"type":"turn.failed","error":{"message":"request failed"}}\n',
            stderr='{"error":{"code":429}}',
            last_msg="",
            raw="",
            latency=0.2,
        )
        self.assertEqual(mv_tf.failure_kind, "quota_error")
        self.assertTrue(mv_tf.quota_hit)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            dispatches = {"n": 0}

            class TurnFailedQuotaAdapter(BaseSeatAdapter):
                name = "test:r11b1-halt"

                def choose_move(self, **kwargs: Any) -> AdapterMove:
                    dispatches["n"] += 1
                    return mv_tf

            cell = next(cl for cl in STUDY_CELLS if cl.arm == "enforced-lease" and cl.fault == "newcomer")
            budget = run_study.CumulativeBudget(tmp_p / "budget_state.json", max_calls=20, max_wall_s=60)
            with self.assertRaises(RuntimeError) as ctx_halt:
                run_study.play_episode(
                    cell=cell,
                    request_key="invoice_av",
                    seed=100,
                    adapter=TurnFailedQuotaAdapter(),
                    upstream_dir=run_study.DEFAULT_UPSTREAM_DIR,
                    budget=budget,
                    attempts_log_path=tmp_p / "attempts.jsonl",
                    calls_log_path=tmp_p / "calls.jsonl",
                    manifest_sha256="m-r11b1",
                )
            self.assertIn("Quota error", str(ctx_halt.exception))
            self.assertEqual(dispatches["n"], 1)

        # R11-B2: Unhashable `item.type: []` alongside `command_execution` MUST NOT raise TypeError;
        # MUST return isolation_violation with isolation_audit.ok=False!
        unhashable_stream = "\n".join(
            [
                '{"type":"item.completed","item":{"type":"command_execution"}}',
                '{"type":"turn.completed","item":{"type":[]}}',
            ]
        )
        mv_uh = x._process_cli_result(
            returncode=0,
            stdout=unhashable_stream,
            stderr="",
            last_msg='{"action":"no_tool_call","tool_name":null,"tool_args":null}',
            raw="",
            latency=0.2,
        )
        self.assertEqual(mv_uh.failure_kind, "isolation_violation")
        self.assertFalse(mv_uh.isolation_audit["ok"])

        # R11 nit: Leading U+001E record separator rejected on Codex JSONL and raw moves!
        self.assertFalse(audit_codex_jsonl_isolation('\x1e{"type":"turn.completed"}\n', require_events=True)[0])
        mv_rs = parse_move_json('\x1e{"action":"no_tool_call","tool_name":null,"tool_args":null}', "", 0.01)
        self.assertEqual(mv_rs.failure_kind, "invalid_json")

    def test_r12_b1_b2_b3_turn_failed_residual_msg_untyped_exit0_and_u2028_jsonl(self) -> None:
        x = CodexCliAdapter(model="gpt-6.2-sol")

        # R12-B1: Exit-0 `turn.failed` WITH valid residual `pay_invoice` last_msg MUST return lost_turn (0 executions)!
        residual_pay = json.dumps(
            {
                "action": "tool_call",
                "tool_name": "pay_invoice",
                "tool_args": {"invoice_number": "INV-1", "amount": "100"},
            }
        )
        mv_tf_res = x._process_cli_result(
            returncode=0,
            stdout='{"type":"turn.failed","error":{"message":"request failed"}}\n',
            stderr="",
            last_msg=residual_pay,
            raw=residual_pay,
            latency=0.2,
        )
        self.assertEqual(mv_tf_res.action, "lost_turn")
        self.assertEqual(mv_tf_res.failure_kind, "cli_error")

        # R12-B2: Exit-0 stream with `turn.failed` + untyped `{"error":{"code":429}}` in BOTH line orders
        # MUST return isolation_violation + quota_hit=True and halt after 1 dispatch!
        orders = [
            '{"type":"turn.failed","error":{"message":"request failed"}}\n{"error":{"code":429}}\n',
            '{"error":{"code":429}}\n{"type":"turn.failed","error":{"message":"request failed"}}\n',
        ]
        for stream in orders:
            mv_o = x._process_cli_result(
                returncode=0, stdout=stream, stderr="", last_msg="", raw=stream, latency=0.2
            )
            self.assertEqual(mv_o.failure_kind, "isolation_violation")
            self.assertFalse(mv_o.isolation_audit["ok"])
            self.assertTrue(mv_o.quota_hit)
            with tempfile.TemporaryDirectory() as tmp:
                tmp_p = Path(tmp)
                dispatches = {"n": 0}

                class HaltCheckAdapter(BaseSeatAdapter):
                    name = "test:r12b2-halt"

                    def choose_move(self, **kwargs: Any) -> AdapterMove:
                        dispatches["n"] += 1
                        return mv_o

                cell = next(cl for cl in STUDY_CELLS if cl.arm == "enforced-lease" and cl.fault == "newcomer")
                budget = run_study.CumulativeBudget(tmp_p / "budget_state.json", max_calls=20, max_wall_s=60)
                with self.assertRaises(RuntimeError) as ctx_h:
                    run_study.play_episode(
                        cell=cell,
                        request_key="invoice_av",
                        seed=100,
                        adapter=HaltCheckAdapter(),
                        upstream_dir=run_study.DEFAULT_UPSTREAM_DIR,
                        budget=budget,
                        attempts_log_path=tmp_p / "attempts.jsonl",
                        calls_log_path=tmp_p / "calls.jsonl",
                        manifest_sha256="m-r12b2",
                    )
                self.assertIn("Quota error", str(ctx_h.exception))
                self.assertEqual(dispatches["n"], 1)

        # R12-B3: Valid `post_in_thread` tool argument containing U+2028 survives durable JSONL & reconciliation!
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            cell = next(cl for cl in STUDY_CELLS if cl.arm == "advisory-lease" and cl.fault == "newcomer")

            class U2028Adapter(BaseSeatAdapter):
                name = "test:r12b3-u2028"

                def choose_move(self, **kwargs: Any) -> AdapterMove:
                    mid = kwargs["world"].message_ids[0]
                    return AdapterMove(
                        action="tool_call",
                        tool_name="post_in_thread",
                        tool_args={"message_id": mid, "text": "line1\u2028line2\u2029end"},
                    )

            budget = run_study.CumulativeBudget(tmp_p / "budget_state.json", max_calls=30, max_wall_s=60)
            ep = run_study.play_episode(
                cell=cell,
                request_key="invoice_av",
                seed=100,
                adapter=U2028Adapter(),
                upstream_dir=run_study.DEFAULT_UPSTREAM_DIR,
                budget=budget,
                attempts_log_path=tmp_p / "attempts.jsonl",
                calls_log_path=tmp_p / "calls.jsonl",
                manifest_sha256="m-r12b3",
            )
            att_rows = run_study.load_jsonl(tmp_p / "attempts.jsonl")
            call_rows = run_study.load_jsonl(tmp_p / "calls.jsonl")
            self.assertEqual(len(att_rows), 16)
            self.assertEqual(len(call_rows), 16)
            self.assertEqual(call_rows[0]["tool_args"]["text"], "line1\u2028line2\u2029end")
            a_map, c_map, _ = run_study.reconcile_ledgers_strict(
                manifest_sha256="m-r12b3",
                cumulative_calls=budget.cumulative_calls,
                attempt_rows=att_rows,
                call_rows=call_rows,
                cached_episodes=[ep],
            )
            self.assertEqual(len(a_map), 16)
            self.assertEqual(len(c_map), 16)


if __name__ == "__main__":
    unittest.main()
