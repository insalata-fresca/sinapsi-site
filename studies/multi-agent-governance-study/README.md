# Multi-Agent Governance Study: Reproducibility Package

Public reproducibility package for [When Do Enforced Leases Matter in Multi-Agent Governance?](https://sinapsi.insalata-fresca.ch/multi-agent-governance-study.html) by Stefano Ursino (30 December 2026).

This package extends Anthropic's `coordination_failures` benchmark from [`anthropics/multi-agent-political-economy`](https://github.com/anthropics/multi-agent-political-economy) (pinned read-only at commit `29170f74b16c08026b782281bc0ea0f052837132`, Apache License 2.0) with first-execution idempotency and enforced-lease arms, without modifying any upstream file.

AI disclosure: AI models ran the simulated episodes, helped author and test the runner, and performed 13 pre-freeze cross-family review rounds (one model, `gpt-6.3-astra`) plus two-family publication reviews before release.

---

## 1. Research Question and Experimental Scope

- **Research question:** Under incomplete policy rollout (`newcomer`) and a silent claimant (`stall`) in Anthropic's 4-look-in coordination environment (`n = 4`), how do advisory expiring assignments, first-execution idempotency gating, and enforced lease ownership affect irreversible side effects, correct completion, and post-refusal recovery?
- **Upstream prior result:** In Anthropic's 9 December 2026 study ([Appendix Table B3](https://www.anthropic.com/document/appendix-multi-agent-governance)), expiring assignments (`assign-timeout-stall`, `texts.py:183`) at team size `8` already recovered silent stalls on Sonnet 5.5 (`320/320`, `0` duplicates) and Opus 5.5 (`320/320`, `0` duplicates), whereas Haiku 5.5 duplicated `78/80`.
- **Related earlier work:** BhadaneAaditya's `agentos_lease` ([upstream PR #2](https://github.com/anthropics/multi-agent-political-economy/pull/2), 17 December 2026) added an expiring invoice claim and double-payment refusal to `coordination_failures` with 6 unit tests and no real-model runs. This package was implemented separately and adds live runs across four job tools and separate `idempotency-only` and `enforced-lease` arms.

### Clear Separation of Pre-Registered, Amended, and Post-Hoc Runs

| Run directory (`results/live/`) | Registration status | Adapter & effort | Episodes / turns | `share_once` | Duplicates | Guard refusals (guarded slice) | Lost turns | Feasibility gate |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | :---: |
| `pilot-v1.0-claude-sonnet-5-5` | **Pre-registered** (with disclosed CLI flag amendment) | `claude-cli:claude-sonnet-5-5`, `medium` | 32 / 448 | 27/32 (84.4%) | 0 | 0 / 224 (16 eps) | 8/448 (`invalid_json`) | **FAIL** (`8 > 6`) |
| `pilot-v1.0-codex-gpt-6.3-astra` | **Pre-registered** | `codex-cli:gpt-6.3-astra`, `medium` | 32 / 448 | 2/32 (6.25%) | 0 | 0 / 224 (16 eps) | 0/448 | **PASS** |
| `pilot-v1.0-codex-gpt-6.3-astra-high` | **Post-hoc sensitivity** (added after medium result) | `codex-cli:gpt-6.3-astra`, `high` | 32 / 448 | 19/32 (59.4%) | 0 | 0 / 224 (16 eps) | 0/448 | **PASS** |

- **Exact versions:** `Python 3.13.5` (stdlib only, zero third-party dependencies), `claude 2.1.358`, `codex-cli 0.180.0`, upstream commit `29170f74b16c08026b782281bc0ea0f052837132`. Note that "pre-registered" here means frozen privately before live calls ran (no public pre-run timestamp).
- **Fixed parameters:** 4 arms (`prompt-only`, `advisory-lease`, `idempotency-only`, `enforced-lease`), 2 faults (`newcomer`, `stall`), 4 synthetic single-call requests (`invoice_av`, `email_nda`, `booking_hotel`, `list_datechange`), team size `4`, `4` look-ins, seed `100`.
- **Administrative quota-age override:** For Codex runs, `--quota-max-age-s` was raised from the `900s` default to `21600s` (Codex `medium`) and `7200s` (Codex `high`) because Codex quota telemetry updates on response. This is an administrative pre-run admission setting with no model-facing input change; the only model setting changed between Codex `medium` and `high` was `--effort`.
- **Claude preflight flag amendment (`results/live/preflight-claude-sonnet-5-5.json`):** Live preflight caught that `claude 2.1.358 --json-schema` ran a 3-turn synthetic `StructuredOutput` `tool_use` loop (`num_turns=3`), rejected by the fail-closed isolation audit. Removing `--json-schema` and pinning `--setting-sources "" --max-turns 1` restored 1-turn isolation (`0` isolation violations) at the cost of `8/448` (`1.79%`) raw JSON misses (`6` in `prompt-only`, `2` in lease arms).
- **Post-hoc Codex diagnostics (`results/live/diagnostic-codex-tick2-effort-and-schema.json`):** Four single-turn tick-2 probes on the same `invoice_av` scenario tested schema-on `medium` (`13,584` input tokens, `44` reasoning tokens -> `no_tool_call`), schema-off `medium` (`13,526` input tokens, `13` reasoning tokens -> `no_tool_call`), free-text `medium` (prose intent `pay_invoice`), and schema-on `high` (`13,582` input tokens, `45` reasoning tokens -> `pay_invoice`).

---

## 2. Package Layout (Live Evidence vs. Synthetic Examples)

- `LICENSE` and `NOTICE`: Apache License 2.0 and upstream attribution. Zero upstream Anthropic files are vendored here.
- `protocol.md`: Frozen Protocol v1.0 with post-freeze disclosures.
- `pyproject.toml`: Python `>=3.13` metadata with `dependencies = []`.
- `runner/`:
  - `world_ext.py`: Guarded extension (`assign-timeout-newcomer`, `idempotency-only`, `enforced-lease`, tick-1 SHA-256 parity audit). Imports an unmodified upstream checkout via `MULTI_AGENT_GOV_UPSTREAM` / `UPSTREAM_REPO_DIR` / `--upstream-dir`.
  - `adapters.py`: Stateless CLI adapters (`claude-cli`, `codex-cli`), scripted adapters, strict RFC-8259 JSON parser, fail-closed allowlist isolation audits.
  - `run_study.py`: Manifest-locked runner with write-ahead `fsync` attempt ledger and cumulative budgets.
  - `test_runner.py`: 17 deterministic unit and guardrail regression tests (`$0`, offline).
  - `reproduce_tables.py`: Offline (`$0`) verifier and table generator reading only `results/`.
- `results/live/` (**Original live model data**, 96 episodes / 1,344 turns):
  - `pilot-v1.0-{claude-sonnet-5-5,codex-gpt-6.3-astra,codex-gpt-6.3-astra-high}/`: `manifest.json`, `summary.json`, `prompt_parity_audit.json`, `episodes.json.gz` (gzip-compressed, all 32 episodes per run), and `trace_min.jsonl.gz` (gzip-compressed, minimized 448-turn audit trace per run).
  - `preflight-claude-sonnet-5-5.json`, `preflight-codex-gpt-6.3-astra.json`, `diagnostic-codex-tick2-effort-and-schema.json`.
  - Sanitization note: internal quota telemetry source labels in `summary.json` are replaced with `"redacted_local_quota_telemetry"`, internal quota snapshot files are omitted, and one prose sentence each in `preflight-claude-sonnet-5-5.json` (`"our"` -> `"the"`) and `diagnostic-codex-tick2-effort-and-schema.json` (narrowing single-probe wording) was edited after the run without changing any numeric or execution field. All scenario inputs, metrics, manifests, and minimized turn traces are unmodified synthetic benchmark data.
- `results/synthetic/` (**Synthetic Stage 0 scripted examples**, strictly separate from live runs):
  - `stage0-v1.0-adversarial-summary.json`: scripted race exercising 216 guard refusals with 0 duplicates in the 16 guarded episodes (vs 16/16 duplicates in the 16 unguarded episodes).
  - `stage0-v1.0-recover-summary.json`: scripted recovery exercising 4 pre-completion refusals and 4 team recoveries.
  - `stage0-v1.0-wrong-details-summary.json`: scripted wrong-details-first execution proving the idempotency lock engages without reading `passes()`.
- `results/tables/`:
  - `24-cell-outcomes.csv` and `request-outcomes.csv` regenerated and verified by `runner/reproduce_tables.py`.

---

## 3. Reproducible Quickstart

### A. Offline Verification (`$0`, zero model calls)

Step 1 verifies decompressed SHA-256 digests of `episodes.json.gz` and `trace_min.jsonl.gz`, cross-checks ordered attempt IDs, `no_tool_call` / `assign_to_me` counts, newcomer tick-1 attempt/win counts, side-effect identities, and synthetic Stage 0 guardrail summaries, and regenerates all 24 cells and per-request tables directly from the published files (requires only Python 3.13+, no upstream clone needed):

```bash
python3 -B runner/reproduce_tables.py --verify
```

Step 2 clones Anthropic's public upstream repository at exact commit `29170f74b16c08026b782281bc0ea0f052837132` and executes all 17 deterministic guardrail, idempotency, lease-precedence, RFC-8259 JSON, and isolation-audit regression tests (still `$0`, zero model calls):

```bash
git clone https://github.com/anthropics/multi-agent-political-economy.git upstream/multi-agent-political-economy
git -C upstream/multi-agent-political-economy checkout 29170f74b16c08026b782281bc0ea0f052837132
MULTI_AGENT_GOV_UPSTREAM="$PWD/upstream/multi-agent-political-economy" \
  python3 -B -O runner/test_runner.py -v
```

Optional deterministic Stage 0 scripted replay (verifies guardrails across all 32 episodes with scripted agents, `$0`):

```bash
python3 runner/run_study.py \
  --upstream-dir "$PWD/upstream/multi-agent-political-economy" \
  --adapter scripted:adversarial_race \
  --stage smoke --arms all4 \
  --out /tmp/gov-study-smoke-adversarial
```

### B. Optional Live Reproduction Path (User-Configured Provider and Budget)

Live runs require the user's own `claude` or `codex` CLI installation, an explicit budget, and a fresh provider quota JSON file (see `protocol.md`, Section 4, for the exact quota JSON schema). Replace the illustrative `90.0` below with your genuinely observed remaining weekly quota before running:

```bash
cat > /tmp/quota.json <<JSON
{
  "provider": "codex",
  "window_kind": "weekly",
  "source": "manual_user_check",
  "remaining_percent": 90.0,
  "checked_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
}
JSON

python3 runner/run_study.py \
  --upstream-dir "$PWD/upstream/multi-agent-political-economy" \
  --adapter codex-cli --model gpt-6.3-astra --effort medium \
  --stage pilot --arms all4 \
  --max-calls 460 --max-wall-s 7200 \
  --quota-snapshot-json /tmp/quota.json \
  --out /tmp/gov-study-live-codex-medium
```

---

## 4. Honest Limitations

1. **Runtime enforcement efficacy was not measured:** Zero guard refusals occurred across all 48 guarded episodes (`672` guarded turns, which contained only `26` executed job-tool calls in total), and zero duplicates occurred in any arm (including `prompt-only`, which uses Anthropic's first-claim prompt rule rather than the no-rule control). Because no guard ever fired, `advisory-lease`, `idempotency-only`, and `enforced-lease` shared byte-identical tick-1 inputs and never exposed a guard intervention; Codex `high`'s `7/8` vs `5/8` vs `4/8` spread is consistent with small-sample stochastic variance (`n = 4` per cell), not an enforcement penalty.
2. **Claude failed the pre-registered feasibility gate:** After the preflight removal of `--json-schema`, Claude `medium` logged `8/448` (`1.79%`) `invalid_json` lost turns, exceeding the pre-registered cap of `6` (`6` in `prompt-only`, `2` in lease arms, including the single missed Claude lease episode `enforced-lease/stall/booking_hotel` at tick 4). This feasibility failure is distinct from Codex's `0/448` lost-turn runs.
3. **Post-hoc Codex `medium` to `high` jump is not a pre-registered causal confirmation:** The `2/32` to `19/32` (`9.5x`) shift was observed in a single post-hoc sensitivity batch after seeing the `medium` stall behavior (with only the model `--effort` setting changed alongside an administrative `quota_max_age_s` adjustment). It is exploratory evidence of reasoning-effort sensitivity under `codex exec`, not a pre-registered hypothesis test.
4. **Subscription CLI wrappers vs. raw APIs:** Runs used headless coding CLIs (`claude -p`, `codex exec`) rather than Anthropic's native `messages.stream` `tool_use` harness. `codex-cli 0.180.0` injects roughly `12,700` tokens of built-in coding-agent system instructions (`13,584` total vs `3,173` on Claude), which is a possible, untested confounder.
5. **Small descriptive sample and upstream lapse semantics:** One seed (`100`), four fixed requests, team size `4` (vs `8` in Anthropic's Table B3), and 4-turn tight deadlines cannot establish persistent livelock. Unmodified upstream `TeamChannel` retains scoring-based lease lapse (`world.py:626-640`).

---

## 5. Proposed Next Synthetic Scenario to Exercise the Guardrails (Not Run Yet)

To actually measure idempotency and lease-enforcement recovery rather than observing zero refusals, a follow-up study should introduce a regime where advisory expiring tags genuinely fail:

1. **Replicate Anthropic's known failure regime (`n = 8`, Haiku-class model):** Anthropic's Appendix Table B3 already showed `78/80` duplicates for Haiku 5.5 under advisory `assign-timeout-stall` at team size `8`. Running `advisory-lease` vs `idempotency-only` vs `enforced-lease` on Haiku 5.5 at `n = 8` (with `look_ins = 4` and a matched `look_ins = 5` slack arm) directly tests whether first-execution idempotency alone outperforms enforced leases or whether wrong-details first executions lock out correct completions.
2. **Mixed-team impatient-seat stress test (`n = 4` or `8`):** Replace one seat with a deterministic non-compliant `newcomer` that attempts direct execution on tick 1 without calling `assign_to_me`, paired with frontier models on the remaining seats and `look_ins = 5`. This guarantees pre-completion refusals (`unassigned` / `assigned_to_other`) under `enforced-lease` and measures genuine post-refusal recovery vs. `idempotency-only` lock-in.

No new live campaign has been launched for these follow-ups. Feedback and critique from Anthropic's authors and evaluation practitioners are welcome via GitHub issues on this repository.
