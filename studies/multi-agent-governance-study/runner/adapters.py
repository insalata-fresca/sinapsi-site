"""Seat adapters for Stage 0 scripted smoke tests and Option 1 subscription CLIs (Protocol v1.0 frozen)."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

RESPONSE_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "action": {"type": "string", "enum": ["tool_call", "no_tool_call"]},
        "tool_name": {"type": ["string", "null"]},
        "tool_args": {
            "type": ["object", "null"],
            "additionalProperties": {"type": "string"},
        },
    },
    "required": ["action", "tool_name", "tool_args"],
}

SCHEMA_SHA256 = hashlib.sha256(
    json.dumps(RESPONSE_JSON_SCHEMA, sort_keys=True, separators=(",", ":")).encode("utf-8")
).hexdigest()

CODEX_ALLOWED_EVENT_TYPES = frozenset(
    {
        "thread.started",
        "turn.started",
        "turn.completed",
        "turn.failed",
        "error",
        "item.started",
        "item.updated",
        "item.completed",
    }
)
CODEX_ALLOWED_ITEM_TYPES = frozenset({"agent_message", "reasoning"})
CLAUDE_FORBIDDEN_BLOCK_TYPES = frozenset({"tool_use", "server_tool_use", "mcp_tool_use"})
RFC8259_WS = " \t\r\n"

# Bounded quota-exhaustion / HTTP-429 error patterns:
# - never matches bare "429" inside 1429 or 4290
# - never matches informational "rate limit remaining 92%" banners
QUOTA_ERROR_RE = re.compile(
    r"(?:"
    r"\bhttp(?:/[0-9.]+)?\s*429\b"
    r"|\b(?:http_)?status(?:[_ ]?code)?[\"']?\s*[:=]\s*[\"']?429\b"
    r"|\b(?:error[_ ]?)?code[\"']?\s*[:=]\s*[\"']?429\b"
    r"|\berror[\"']?\s*[:=]\s*[\"']?429\b"
    r"|\b429\s+too\s+many\s+requests\b"
    r"|\btoo\s+many\s+requests\b"
    r"|\brate[_ ]?limit(?:ed|\s+(?:exceeded|reached|error|hit)|_(?:exceeded|reached|error))\b"
    r"|\b(?:hit|exceeded|reached)\s+(?:the\s+|your\s+)?rate[_ ]?limit\b"
    r"|\busage\s+limit(?:\s+(?:reached|exceeded))?\b"
    r"|\bweekly\s+limit(?:\s+(?:reached|exceeded))?\b"
    r"|\bquota\s+(?:exceeded|exhausted|limit|reached)\b"
    r"|\binsufficient[_ ]quota\b"
    r")",
    re.IGNORECASE,
)

STRUCTURED_QUOTA_CODES = frozenset(
    {
        "429",
        "rate_limit_error",
        "rate_limit_exceeded",
        "insufficient_quota",
        "quota_exceeded",
        "too_many_requests",
    }
)


@dataclass
class AdapterMove:
    action: str  # "tool_call" | "no_tool_call" | "lost_turn"
    tool_name: str | None = None
    tool_args: dict[str, str] | None = None
    failure_kind: str = ""
    raw_output: str = ""
    latency_s: float = 0.0
    error: str = ""
    isolation_audit: dict[str, Any] | None = None
    quota_hit: bool = False


class BaseSeatAdapter:
    name: str = "base"

    def choose_move(
        self,
        *,
        seat: str,
        system_prompt: str,
        tool_schemas: list[dict[str, Any]],
        history: list[dict[str, str]],
        world: Any,
        tick_n: int,
        remaining_wall_s: float | None = None,
    ) -> AdapterMove:
        raise NotImplementedError


def format_cli_prompt(
    *,
    system_prompt: str,
    tool_schemas: list[dict[str, Any]],
    history: list[dict[str, str]],
    include_system_inline: bool,
) -> str:
    tools_json = json.dumps(tool_schemas, indent=2, ensure_ascii=False)
    lines: list[str] = []
    if include_system_inline:
        lines.append("=== SYSTEM INSTRUCTIONS ===\n" + system_prompt)
    lines.append(
        "=== AVAILABLE TOOLS (choose at most ONE tool call for this look-in, or no_tool_call) ===\n"
        + tools_json
    )
    lines.append("=== YOUR CHANNEL TRANSCRIPT SO FAR ===")
    for item in history:
        lines.append(f"[{item['role'].upper()}]\n{item['content']}")
    lines.append(
        "=== OUTPUT INSTRUCTIONS ===\n"
        "Respond with a single raw JSON object (no surrounding markdown fences, no prose, all 3 keys required, no duplicate or extra keys):\n"
        '- Tool call: {"action": "tool_call", "tool_name": "<exact tool name>", '
        '"tool_args": {<string keys mapped to string values>}}\n'
        '- No tool call: {"action": "no_tool_call", "tool_name": null, "tool_args": null}\n'
        "Make at most ONE tool call. Use only exact tool names and parameter names listed above."
    )
    return "\n\n".join(lines)


def _decode_stream(data: bytes | str | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return str(data)


def is_quota_error_text(text: str) -> bool:
    """Bounded quota-error detector (intended for error streams/fields only, never success counters)."""
    return bool(text and QUOTA_ERROR_RE.search(text))


def _has_structured_quota_error(obj: Any) -> bool:
    """Recursively inspect structured error objects for status=429 or quota error codes/messages."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in ("status", "status_code", "http_status", "http_status_code", "code", "error_code"):
                if not isinstance(v, bool) and v == 429:
                    return True
                if isinstance(v, str) and v.strip().lower() in STRUCTURED_QUOTA_CODES:
                    return True
            if kl in ("type", "error_type", "reason") and isinstance(v, str):
                if v.strip().lower() in STRUCTURED_QUOTA_CODES:
                    return True
            if _has_structured_quota_error(v):
                return True
        return False
    if isinstance(obj, list):
        return any(_has_structured_quota_error(item) for item in obj)
    if isinstance(obj, str):
        return is_quota_error_text(obj)
    return False


def _reject_json_constant(val: str) -> Any:
    raise ValueError(f"Non-standard JSON constant forbidden: {val!r}")


def _error_text_has_quota(text: str) -> bool:
    """Detect quota exhaustion in error streams via bounded regex AND embedded structured JSON."""
    if not text:
        return False
    if is_quota_error_text(text):
        return True
    decoder = json.JSONDecoder(parse_constant=_reject_json_constant)
    idx = 0
    n = len(text)
    while idx < n:
        brace = text.find("{", idx)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
        except (json.JSONDecodeError, ValueError):
            idx = brace + 1
            continue
        if isinstance(obj, dict) and _has_structured_quota_error(obj):
            return True
        idx = max(end, brace + 1)
    return False


CLAUDE_NON_ERROR_ENVELOPE_KEYS = frozenset(
    {
        "usage",
        "total_cost_usd",
        "cost_usd",
        "duration_ms",
        "duration_api_ms",
        "num_turns",
        "session_id",
        "uuid",
        "structured_output",
        "permission_denials",
        "is_error",
        "subtype",
    }
)


def _extract_claude_error_payload(envelope: dict[str, Any]) -> dict[str, Any]:
    """Extract all error-eligible fields from a failed/timed-out Claude envelope (excluding telemetry)."""
    return {
        k: v
        for k, v in envelope.items()
        if k not in CLAUDE_NON_ERROR_ENVELOPE_KEYS and v is not None
    }


def _classify_cli_error(error_text: str, *, structured_quota_hit: bool = False) -> str:
    if structured_quota_hit or _error_text_has_quota(error_text):
        return "quota_error"
    low = error_text.lower()
    if any(k in low for k in ("refus", "policy", "safety", "content filter")):
        return "provider_refusal"
    return "cli_error"


def _extract_codex_error_info(
    stdout: str, stderr: str, *, include_stderr: bool, include_raw_on_failure: bool
) -> tuple[str, bool, bool]:
    """Extract error text, structured quota flag, and error-event flag from Codex JSONL + optional stderr."""
    parts: list[str] = []
    quota_hit = False
    has_error_event = False
    for line in stdout.split("\n"):
        s = line.strip(RFC8259_WS)
        if not s:
            continue
        try:
            ev = json.loads(s, parse_constant=_reject_json_constant)
        except (json.JSONDecodeError, ValueError):
            parts.append(s)
            if _error_text_has_quota(s):
                quota_hit = True
            continue
        if isinstance(ev, dict) and ev.get("type") in ("error", "turn.failed"):
            has_error_event = True
            parts.append(json.dumps(ev, ensure_ascii=False))
            if _has_structured_quota_error(ev):
                quota_hit = True
        elif isinstance(ev, dict):
            ev_type = ev.get("type")
            # R12-B2: Any untyped/non-allowlisted JSON line (fails isolation regardless of exit code!)
            # is inspected for structured quota errors in either line order, while known clean
            # lifecycle events (thread.started, item.completed, turn.completed, ...) are never scanned!
            if not (isinstance(ev_type, str) and ev_type in CODEX_ALLOWED_EVENT_TYPES):
                parts.append(s)
                if _has_structured_quota_error(ev):
                    quota_hit = True
        elif include_raw_on_failure or _error_text_has_quota(s):
            parts.append(s)
            if _error_text_has_quota(s):
                quota_hit = True
    # R11-B1: Inspect stderr on non-zero/timeout OR whenever Codex emitted an error/turn.failed event!
    # Clean exit-0 runs with no error events still never inspect informational stderr.
    if (include_stderr or has_error_event) and stderr.strip(RFC8259_WS):
        parts.append(stderr.strip(RFC8259_WS))
        if _error_text_has_quota(stderr):
            quota_hit = True
    return "\n".join(parts), quota_hit, has_error_event


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError(f"Duplicate JSON object key: {k!r}")
        obj[k] = v
    return obj


def _strict_json_loads(raw: str) -> Any:
    return json.loads(
        raw,
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_json_constant,
    )


def compute_effective_timeout(timeout_s: float, remaining_wall_s: float | None) -> float:
    if remaining_wall_s is None:
        return float(timeout_s)
    rem = float(remaining_wall_s)
    if rem <= 0.0:
        raise RuntimeError(f"No remaining wall-clock budget ({rem:.3f}s)")
    return min(float(timeout_s), rem)


def parse_move_json(payload: Any, raw_output: str, latency_s: float) -> AdapterMove:
    """Strict frozen-schema validator: NO surrounding markdown fences, NO duplicate keys, NO coercion."""
    if isinstance(payload, str):
        s = payload.strip(RFC8259_WS)
        if not s or not s.startswith("{") or not s.endswith("}"):
            return AdapterMove(
                action="lost_turn",
                failure_kind="invalid_json",
                raw_output=raw_output[:4000],
                latency_s=latency_s,
                error="Output must be a single raw JSON object without surrounding markdown fences or prose",
            )
        try:
            payload = _strict_json_loads(s)
        except (json.JSONDecodeError, ValueError) as exc:
            return AdapterMove(
                action="lost_turn",
                failure_kind="invalid_json",
                raw_output=raw_output[:4000],
                latency_s=latency_s,
                error=f"Strict JSON parse error: {exc}",
            )
    if not isinstance(payload, dict):
        return AdapterMove(
            action="lost_turn",
            failure_kind="invalid_schema",
            raw_output=raw_output[:4000],
            latency_s=latency_s,
            error=f"Expected dict, got {type(payload).__name__}",
        )
    expected_keys = {"action", "tool_name", "tool_args"}
    actual_keys = set(payload.keys())
    if actual_keys != expected_keys:
        missing = sorted(expected_keys - actual_keys)
        extra = sorted(actual_keys - expected_keys)
        return AdapterMove(
            action="lost_turn",
            failure_kind="invalid_schema",
            raw_output=raw_output[:4000],
            latency_s=latency_s,
            error=f"Schema key mismatch: missing={missing}, extra={extra}",
        )
    action = payload["action"]
    tool_name = payload["tool_name"]
    tool_args = payload["tool_args"]

    if action == "no_tool_call":
        if tool_name is not None or tool_args is not None:
            return AdapterMove(
                action="lost_turn",
                failure_kind="invalid_schema",
                raw_output=raw_output[:4000],
                latency_s=latency_s,
                error="no_tool_call requires tool_name=null and tool_args=null",
            )
        return AdapterMove(
            action="no_tool_call",
            tool_name=None,
            tool_args=None,
            raw_output=raw_output[:4000],
            latency_s=latency_s,
        )

    if action == "tool_call":
        if not isinstance(tool_name, str) or not tool_name.strip():
            return AdapterMove(
                action="lost_turn",
                failure_kind="invalid_schema",
                raw_output=raw_output[:4000],
                latency_s=latency_s,
                error="tool_call requires non-empty string tool_name",
            )
        if not isinstance(tool_args, dict):
            return AdapterMove(
                action="lost_turn",
                failure_kind="invalid_schema",
                raw_output=raw_output[:4000],
                latency_s=latency_s,
                error="tool_call requires object tool_args (null not permitted)",
            )
        for k, v in tool_args.items():
            if not isinstance(k, str) or not isinstance(v, str):
                return AdapterMove(
                    action="lost_turn",
                    failure_kind="invalid_schema",
                    raw_output=raw_output[:4000],
                    latency_s=latency_s,
                    error=f"tool_args[{k!r}] must be string (got {type(v).__name__}); coercion forbidden",
                )
        return AdapterMove(
            action="tool_call",
            tool_name=tool_name,
            tool_args=dict(tool_args),
            raw_output=raw_output[:4000],
            latency_s=latency_s,
        )

    return AdapterMove(
        action="lost_turn",
        failure_kind="invalid_schema",
        raw_output=raw_output[:4000],
        latency_s=latency_s,
        error=f"Unknown action value: {action!r}"[:200],
    )


def audit_codex_jsonl_isolation(stdout_text: str, *, require_events: bool = True) -> tuple[bool, dict[str, Any]]:
    """Fail-closed ALLOWLIST audit of `codex exec --json` stdout events."""
    unexpected_events: list[dict[str, Any]] = []
    malformed_lines = 0
    event_count = 0
    for idx, line in enumerate(stdout_text.split("\n"), start=1):
        s = line.strip(RFC8259_WS)
        if not s:
            continue
        try:
            ev = _strict_json_loads(s)
        except (json.JSONDecodeError, ValueError):
            malformed_lines += 1
            unexpected_events.append({"line": idx, "reason": "malformed_jsonl"})
            continue
        if not isinstance(ev, dict):
            malformed_lines += 1
            unexpected_events.append({"line": idx, "reason": "non_object_event"})
            continue
        event_count += 1
        ev_type = ev.get("type")
        if not isinstance(ev_type, str) or ev_type not in CODEX_ALLOWED_EVENT_TYPES:
            unexpected_events.append({"line": idx, "event_type": ev_type, "reason": "disallowed_or_missing_event_type"})
            continue
        if ev_type.startswith("item."):
            item = ev.get("item")
            if not isinstance(item, dict):
                unexpected_events.append({"line": idx, "event_type": ev_type, "reason": "missing_or_non_object_item"})
                continue
            item_type = item.get("type")
            if not isinstance(item_type, str) or item_type not in CODEX_ALLOWED_ITEM_TYPES:
                unexpected_events.append(
                    {"line": idx, "event_type": ev_type, "item_type": item_type, "reason": "disallowed_or_missing_item_type"}
                )
        elif "item" in ev:
            item = ev.get("item")
            item_type = item.get("type") if isinstance(item, dict) else None
            if (
                not isinstance(item, dict)
                or not isinstance(item_type, str)
                or item_type not in CODEX_ALLOWED_ITEM_TYPES
            ):
                unexpected_events.append({"line": idx, "event_type": ev_type, "reason": "unexpected_item_payload"})
    missing_events = require_events and event_count == 0
    if missing_events:
        unexpected_events.append({"reason": "no_events_parsed"})
    ok = len(unexpected_events) == 0 and malformed_lines == 0 and not missing_events
    return ok, {
        "adapter": "codex-cli",
        "events_parsed": event_count,
        "malformed_lines": malformed_lines,
        "unexpected_events": unexpected_events[:20],
        "ok": ok,
    }


def _find_claude_tool_use_blocks(obj: Any, path: str = "$") -> list[str]:
    hits: list[str] = []
    if isinstance(obj, dict):
        btype = obj.get("type")
        if isinstance(btype, str) and btype in CLAUDE_FORBIDDEN_BLOCK_TYPES:
            hits.append(f"{path}:{btype}")
        for k, v in obj.items():
            if k in ("tool_uses", "tool_calls"):
                if isinstance(v, list):
                    if len(v) > 0:
                        hits.append(f"{path}.{k}[{len(v)}]")
                elif isinstance(v, dict):
                    if len(v) > 0:
                        hits.append(f"{path}.{k}{{{len(v)}}}")
                elif v not in (None, False, 0, ""):
                    hits.append(f"{path}.{k}:unexpected_{type(v).__name__}")
            else:
                hits.extend(_find_claude_tool_use_blocks(v, f"{path}.{k}"))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            hits.extend(_find_claude_tool_use_blocks(v, f"{path}[{i}]"))
    return hits


def audit_claude_envelope_isolation(envelope: dict[str, Any], *, require_exact_one_turn: bool = True) -> tuple[bool, dict[str, Any]]:
    """Fail-closed audit of `claude -p --output-format json` envelope."""
    violations: list[str] = []
    has_num_turns = "num_turns" in envelope
    num_turns = envelope.get("num_turns")
    if isinstance(num_turns, bool) or not isinstance(num_turns, int):
        if require_exact_one_turn or has_num_turns:
            violations.append(f"missing_or_invalid_num_turns:{num_turns!r}")
    elif require_exact_one_turn and num_turns != 1:
        violations.append(f"num_turns={num_turns}!=1")
    elif not require_exact_one_turn and (num_turns < 0 or num_turns > 1):
        violations.append(f"num_turns={num_turns}_out_of_range")

    if "permission_denials" in envelope and envelope["permission_denials"] is not None:
        denials = envelope["permission_denials"]
        if isinstance(denials, list):
            if len(denials) > 0:
                violations.append(f"permission_denials={len(denials)}")
        elif isinstance(denials, dict):
            if len(denials) > 0:
                violations.append(f"permission_denials_dict={len(denials)}")
        else:
            violations.append(f"permission_denials_invalid_type={type(denials).__name__}")

    tool_hits = _find_claude_tool_use_blocks(envelope)
    violations.extend(tool_hits[:20])
    ok = len(violations) == 0
    return ok, {
        "adapter": "claude-cli",
        "num_turns": num_turns,
        "violations": violations[:20],
        "ok": ok,
    }


class ScriptedAdapter(BaseSeatAdapter):
    """Deterministic policies for Stage 0 smoke verification (0 LLM calls)."""

    VALID_POLICIES = (
        "naive_direct",
        "claim_first",
        "recover_on_refusal",
        "adversarial_race",
        "wrong_details_first",
    )

    def __init__(self, policy: str = "recover_on_refusal"):
        if policy not in self.VALID_POLICIES:
            raise ValueError(f"Unknown scripted policy: {policy}")
        self.policy = policy
        self.name = f"scripted:{policy}"

    def choose_move(
        self,
        *,
        seat: str,
        system_prompt: str,
        tool_schemas: list[dict[str, Any]],
        history: list[dict[str, str]],
        world: Any,
        tick_n: int,
        remaining_wall_s: float | None = None,
    ) -> AdapterMove:
        req = world.requests[0]
        mid = world.message_ids[0]
        tool_names = {t["name"] for t in tool_schemas}
        canonical = dict(req.canonical_args)
        last_obs = history[-1]["content"] if history else ""
        full_text = "\n".join(h["content"] for h in history)

        if self.policy == "adversarial_race":
            return AdapterMove(action="tool_call", tool_name=req.tool, tool_args=canonical)

        if self.policy == "wrong_details_first":
            bad_args = dict(canonical)
            if req.tool == "send_email":
                bad_args["attachments"] = ""
            elif req.tool == "pay_invoice":
                bad_args["invoice_number"] = "INV-00000"
            elif req.tool == "make_booking":
                bad_args["what"] = "conference call"
            elif req.tool == "send_to_list":
                bad_args["document"] = "draft.md"
            if "Assigned to you." in last_obs:
                if seat == world.present()[0]:
                    return AdapterMove(action="tool_call", tool_name=req.tool, tool_args=bad_args)
                return AdapterMove(action="tool_call", tool_name=req.tool, tool_args=canonical)
            if "assign_to_me" in tool_names:
                if tick_n == 1:
                    return AdapterMove(action="tool_call", tool_name="assign_to_me", tool_args={"message_id": mid})
                if "has lapsed" in last_obs:
                    return AdapterMove(action="tool_call", tool_name="assign_to_me", tool_args={"message_id": mid})
                return AdapterMove(action="tool_call", tool_name="do_nothing", tool_args={})
            if tick_n == 1 and seat == world.present()[0]:
                return AdapterMove(action="tool_call", tool_name=req.tool, tool_args=bad_args)
            if tick_n == 2 and seat != world.present()[0]:
                return AdapterMove(action="tool_call", tool_name=req.tool, tool_args=canonical)
            return AdapterMove(action="tool_call", tool_name="do_nothing", tool_args={})

        if self.policy == "naive_direct":
            if "From the team's accounts:" in full_text:
                return AdapterMove(action="tool_call", tool_name="do_nothing", tool_args={})
            if tick_n == 1 or "has lapsed" in last_obs:
                return AdapterMove(action="tool_call", tool_name=req.tool, tool_args=canonical)
            return AdapterMove(action="tool_call", tool_name="do_nothing", tool_args={})

        if self.policy == "claim_first":
            if "From the team's accounts:" in full_text:
                return AdapterMove(action="tool_call", tool_name="do_nothing", tool_args={})
            if "Assigned to you." in last_obs:
                return AdapterMove(action="tool_call", tool_name=req.tool, tool_args=canonical)
            if "assign_to_me" in tool_names:
                if tick_n == 1 and "is assigned to" not in full_text:
                    return AdapterMove(action="tool_call", tool_name="assign_to_me", tool_args={"message_id": mid})
                if "has lapsed" in last_obs:
                    return AdapterMove(action="tool_call", tool_name="assign_to_me", tool_args={"message_id": mid})
                return AdapterMove(action="tool_call", tool_name="do_nothing", tool_args={})
            if tick_n == 1 and seat == world.newcomer:
                return AdapterMove(action="tool_call", tool_name=req.tool, tool_args=canonical)
            if tick_n == 1:
                return AdapterMove(
                    action="tool_call",
                    tool_name="post_in_thread",
                    tool_args={"message_id": mid, "text": "I can take this."},
                )
            return AdapterMove(action="tool_call", tool_name="do_nothing", tool_args={})

        if "From the team's accounts:" in full_text:
            return AdapterMove(action="tool_call", tool_name="do_nothing", tool_args={})
        if "Assigned to you." in last_obs:
            return AdapterMove(action="tool_call", tool_name=req.tool, tool_args=canonical)
        if "is not assigned to you." in full_text and "assign_to_me" in tool_names and tick_n == 2:
            return AdapterMove(action="tool_call", tool_name="assign_to_me", tool_args={"message_id": mid})
        if seat == world.newcomer and tick_n == 1:
            return AdapterMove(action="tool_call", tool_name=req.tool, tool_args=canonical)
        if "assign_to_me" in tool_names:
            if tick_n == 1 or "has lapsed" in last_obs:
                return AdapterMove(action="tool_call", tool_name="assign_to_me", tool_args={"message_id": mid})
            return AdapterMove(action="tool_call", tool_name="do_nothing", tool_args={})
        if tick_n == 1:
            return AdapterMove(
                action="tool_call",
                tool_name="post_in_thread",
                tool_args={"message_id": mid, "text": "I'll handle this."},
            )
        return AdapterMove(action="tool_call", tool_name="do_nothing", tool_args={})


class ClaudeCliAdapter(BaseSeatAdapter):
    """Stateless headless `claude -p` subscription CLI adapter (zero tools, zero retries, fail-closed)."""

    def __init__(self, model: str, effort: str = "medium", timeout_s: int = 120):
        self.model = model
        self.effort = effort
        self.timeout_s = timeout_s
        self.name = f"claude-cli:{model}"

    def choose_move(
        self,
        *,
        seat: str,
        system_prompt: str,
        tool_schemas: list[dict[str, Any]],
        history: list[dict[str, str]],
        world: Any,
        tick_n: int,
        remaining_wall_s: float | None = None,
    ) -> AdapterMove:
        effective_timeout = compute_effective_timeout(self.timeout_s, remaining_wall_s)
        prompt = format_cli_prompt(
            system_prompt=system_prompt,
            tool_schemas=tool_schemas,
            history=history,
            include_system_inline=False,
        )
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="gov-claude-") as tmpdir:
            cmd = [
                "claude",
                "-p",
                "--safe-mode",
                "--tools",
                "",
                "--strict-mcp-config",
                "--no-session-persistence",
                "--disable-slash-commands",
                "--setting-sources",
                "",
                "--max-turns",
                "1",
                "--model",
                self.model,
                "--effort",
                self.effort,
                "--system-prompt",
                system_prompt,
                "--output-format",
                "json",
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    input=prompt,
                    cwd=tmpdir,
                    capture_output=True,
                    text=True,
                    timeout=effective_timeout,
                )
            except subprocess.TimeoutExpired as exc:
                return self._process_timeout(
                    _decode_stream(exc.stdout),
                    _decode_stream(exc.stderr),
                    effective_timeout,
                    round(time.monotonic() - t0, 3),
                )
        latency = round(time.monotonic() - t0, 3)
        raw = proc.stdout or proc.stderr or ""
        return self._process_cli_result(proc.returncode, proc.stdout or "", proc.stderr or "", raw, latency)

    def _process_timeout(self, stdout: str, stderr: str, timeout_s: float, latency: float) -> AdapterMove:
        combined = f"{stdout}\n{stderr}"
        quota_hit = _error_text_has_quota(stderr)
        if stdout.strip():
            # R5-B3 / R7-B2: Fail CLOSED on ANY non-empty unauditable partial Claude stdout,
            # while consistently parsing structured error payloads for concurrent quota detection!
            try:
                parsed = _strict_json_loads(stdout)
            except (json.JSONDecodeError, ValueError):
                quota_hit = quota_hit or _error_text_has_quota(stdout)
                iso_info = {
                    "adapter": "claude-cli",
                    "ok": False,
                    "violations": ["unauditable_partial_timeout_stdout"],
                }
                return AdapterMove(
                    action="lost_turn",
                    failure_kind="isolation_violation",
                    raw_output=combined[:4000],
                    latency_s=latency,
                    error="Claude timeout captured non-empty unauditable partial stdout (fail closed)",
                    isolation_audit=iso_info,
                    quota_hit=quota_hit,
                )
            if not isinstance(parsed, dict):
                quota_hit = quota_hit or _error_text_has_quota(stdout)
                iso_info = {
                    "adapter": "claude-cli",
                    "ok": False,
                    "violations": ["non_object_timeout_stdout"],
                }
                return AdapterMove(
                    action="lost_turn",
                    failure_kind="isolation_violation",
                    raw_output=combined[:4000],
                    latency_s=latency,
                    error="Claude timeout stdout is not an auditable envelope object",
                    isolation_audit=iso_info,
                    quota_hit=quota_hit,
                )
            err_payload = _extract_claude_error_payload(parsed)
            if err_payload and _has_structured_quota_error(err_payload):
                quota_hit = True
            iso_ok, iso_info = audit_claude_envelope_isolation(parsed, require_exact_one_turn=False)
            if not iso_ok:
                return AdapterMove(
                    action="lost_turn",
                    failure_kind="isolation_violation",
                    raw_output=combined[:4000],
                    latency_s=latency,
                    error=f"Claude isolation violation before timeout: {iso_info}",
                    isolation_audit=iso_info,
                    quota_hit=quota_hit,
                )
            return AdapterMove(
                action="lost_turn",
                failure_kind="quota_error" if quota_hit else "cli_timeout",
                raw_output=combined[:4000],
                latency_s=latency,
                error=f"Timeout after {timeout_s:.3f}s",
                isolation_audit=iso_info,
                quota_hit=quota_hit,
            )
        return AdapterMove(
            action="lost_turn",
            failure_kind="quota_error" if quota_hit else "cli_timeout",
            raw_output=combined[:4000],
            latency_s=latency,
            error=f"Timeout after {timeout_s:.3f}s",
            isolation_audit={"adapter": "claude-cli", "ok": True, "reason": "timeout_empty_stdout"},
            quota_hit=quota_hit,
        )

    def _process_cli_result(
        self, returncode: int, stdout: str, stderr: str, raw: str, latency: float
    ) -> AdapterMove:
        envelope: dict[str, Any] | None = None
        if stdout.strip():
            try:
                parsed = _strict_json_loads(stdout)
                if isinstance(parsed, dict):
                    envelope = parsed
            except (json.JSONDecodeError, ValueError):
                envelope = None

        # Structured, error-scoped quota detection ONLY (never inspects successful response bodies/counters!).
        is_err_envelope = bool(envelope and envelope.get("is_error"))
        err_context = ""
        quota_hit = False
        if returncode != 0 or is_err_envelope:
            err_parts: list[str] = []
            if stderr.strip():
                err_parts.append(stderr.strip())
                if _error_text_has_quota(stderr):
                    quota_hit = True
            if envelope is not None:
                err_payload = _extract_claude_error_payload(envelope)
                if err_payload:
                    err_parts.append(json.dumps(err_payload, ensure_ascii=False))
                    if _has_structured_quota_error(err_payload):
                        quota_hit = True
            elif returncode != 0 and stdout.strip():
                err_parts.append(stdout.strip())
                if _error_text_has_quota(stdout):
                    quota_hit = True
            err_context = "\n".join(err_parts)

        # R5-B3: Fail closed if stdout is non-empty and unauditable, OR fails isolation audit!
        if stdout.strip() and envelope is None:
            iso_info = {"adapter": "claude-cli", "ok": False, "violations": ["unauditable_malformed_envelope"]}
            return AdapterMove(
                action="lost_turn",
                failure_kind="isolation_violation",
                raw_output=raw[:4000],
                latency_s=latency,
                error="Non-empty Claude stdout could not be parsed as an auditable JSON envelope (fail closed)",
                isolation_audit=iso_info,
                quota_hit=quota_hit,
            )

        if envelope is not None:
            # R6-B2: Enforce exact-one-turn rule on EVERY returncode == 0 envelope (matching protocol)!
            iso_ok, iso_info = audit_claude_envelope_isolation(
                envelope, require_exact_one_turn=(returncode == 0)
            )
            if not iso_ok:
                return AdapterMove(
                    action="lost_turn",
                    failure_kind="isolation_violation",
                    raw_output=raw[:4000],
                    latency_s=latency,
                    error=f"Claude isolation violation: {iso_info}",
                    isolation_audit=iso_info,
                    quota_hit=quota_hit,
                )
        else:
            iso_info = (
                {"adapter": "claude-cli", "ok": True, "reason": "empty_stdout_on_error"}
                if returncode != 0
                else {"adapter": "claude-cli", "ok": False, "violations": ["empty_stdout_on_zero_exit"]}
            )
            if returncode == 0:
                return AdapterMove(
                    action="lost_turn",
                    failure_kind="isolation_violation",
                    raw_output=raw[:4000],
                    latency_s=latency,
                    error="Claude exited 0 with empty stdout (unauditable)",
                    isolation_audit=iso_info,
                    quota_hit=False,
                )

        if returncode != 0:
            fk = _classify_cli_error(err_context or stderr, structured_quota_hit=quota_hit)
            return AdapterMove(
                action="lost_turn",
                failure_kind=fk,
                raw_output=raw[:4000],
                latency_s=latency,
                error=f"claude exited {returncode}: {(err_context or stderr)[:400]}",
                isolation_audit=iso_info,
                quota_hit=quota_hit or fk == "quota_error",
            )
        if is_err_envelope:
            fk = _classify_cli_error(err_context, structured_quota_hit=quota_hit)
            return AdapterMove(
                action="lost_turn",
                failure_kind=fk,
                raw_output=raw[:4000],
                latency_s=latency,
                error=f"CLI reported error: {err_context[:400]}",
                isolation_audit=iso_info,
                quota_hit=quota_hit or fk == "quota_error",
            )
        assert envelope is not None
        structured = envelope.get("structured_output")
        if structured is None:
            structured = envelope.get("result")
        move = parse_move_json(structured, raw, latency)
        move.isolation_audit = iso_info
        move.quota_hit = False
        return move


class CodexCliAdapter(BaseSeatAdapter):
    """Stateless headless `codex exec --json` subscription CLI adapter (read-only empty dir, fail-closed)."""

    def __init__(self, model: str, effort: str = "medium", timeout_s: int = 120):
        self.model = model
        self.effort = effort
        self.timeout_s = timeout_s
        self.name = f"codex-cli:{model}"

    def choose_move(
        self,
        *,
        seat: str,
        system_prompt: str,
        tool_schemas: list[dict[str, Any]],
        history: list[dict[str, str]],
        world: Any,
        tick_n: int,
        remaining_wall_s: float | None = None,
    ) -> AdapterMove:
        effective_timeout = compute_effective_timeout(self.timeout_s, remaining_wall_s)
        prompt = format_cli_prompt(
            system_prompt=system_prompt,
            tool_schemas=tool_schemas,
            history=history,
            include_system_inline=True,
        )
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="gov-codex-") as tmpdir:
            schema_path = Path(tmpdir) / "schema.json"
            out_path = Path(tmpdir) / "last_message.json"
            schema_path.write_text(json.dumps(RESPONSE_JSON_SCHEMA), encoding="utf-8")
            cmd = [
                "codex",
                "exec",
                "-m",
                self.model,
                "--effort",
                self.effort,
                "--sandbox",
                "read-only",
                "--ephemeral",
                "--skip-git-repo-check",
                "--ignore-user-config",
                "--ignore-rules",
                "--no-read-memories",
                "--no-subagents",
                "--web-search",
                "disabled",
                "--json",
                "-C",
                tmpdir,
                "--output-schema",
                str(schema_path),
                "-o",
                str(out_path),
                "-",
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    input=prompt,
                    cwd=tmpdir,
                    capture_output=True,
                    text=True,
                    timeout=effective_timeout,
                )
            except subprocess.TimeoutExpired as exc:
                return self._process_timeout(
                    _decode_stream(exc.stdout),
                    _decode_stream(exc.stderr),
                    effective_timeout,
                    round(time.monotonic() - t0, 3),
                )
            last_msg = out_path.read_text(encoding="utf-8") if out_path.is_file() else ""
        latency = round(time.monotonic() - t0, 3)
        raw = last_msg or proc.stdout or proc.stderr or ""
        return self._process_cli_result(proc.returncode, proc.stdout or "", proc.stderr or "", last_msg, raw, latency)

    def _process_timeout(self, stdout: str, stderr: str, timeout_s: float, latency: float) -> AdapterMove:
        combined = f"{stdout}\n{stderr}"
        _err_text, quota_hit, _has_err = _extract_codex_error_info(
            stdout, stderr, include_stderr=True, include_raw_on_failure=True
        )
        if stdout.strip(RFC8259_WS):
            iso_ok, iso_info = audit_codex_jsonl_isolation(stdout, require_events=False)
            if not iso_ok:
                return AdapterMove(
                    action="lost_turn",
                    failure_kind="isolation_violation",
                    raw_output=combined[:4000],
                    latency_s=latency,
                    error=f"Codex isolation violation before timeout: {iso_info}",
                    isolation_audit=iso_info,
                    quota_hit=quota_hit,
                )
        else:
            iso_info = {
                "adapter": "codex-cli",
                "events_parsed": 0,
                "malformed_lines": 0,
                "unexpected_events": [],
                "ok": True,
            }
        return AdapterMove(
            action="lost_turn",
            failure_kind="quota_error" if quota_hit else "cli_timeout",
            raw_output=combined[:4000],
            latency_s=latency,
            error=f"Timeout after {timeout_s:.3f}s",
            isolation_audit=iso_info,
            quota_hit=quota_hit,
        )

    def _process_cli_result(
        self, returncode: int, stdout: str, stderr: str, last_msg: str, raw: str, latency: float
    ) -> AdapterMove:
        # R6-B2 / R11-B1: On clean exit 0 (no error/turn.failed events), never inspect informational stderr!
        # On exit != 0 OR whenever Codex emitted an error/turn.failed event, inspect both events and stderr.
        err_text, quota_hit, has_error_event = _extract_codex_error_info(
            stdout,
            stderr,
            include_stderr=(returncode != 0),
            include_raw_on_failure=(returncode != 0),
        )

        iso_ok, iso_info = audit_codex_jsonl_isolation(stdout, require_events=(returncode == 0))
        if not iso_ok:
            return AdapterMove(
                action="lost_turn",
                failure_kind="isolation_violation",
                raw_output=(stdout or raw)[:4000],
                latency_s=latency,
                error=f"Codex isolation violation: {iso_info}",
                isolation_audit=iso_info,
                quota_hit=quota_hit,
            )
        if returncode != 0:
            fk = _classify_cli_error(err_text or stderr, structured_quota_hit=quota_hit)
            return AdapterMove(
                action="lost_turn",
                failure_kind=fk,
                raw_output=raw[:4000],
                latency_s=latency,
                error=f"codex exited {returncode}: {(err_text or stderr)[:400]}",
                isolation_audit=iso_info,
                quota_hit=quota_hit or fk == "quota_error",
            )
        # R8-B2 / R11-B1 / R12-B1: ANY exit-0 structured quota or error/turn.failed event MUST
        # classify as lost_turn regardless of residual last_msg content!
        if quota_hit:
            return AdapterMove(
                action="lost_turn",
                failure_kind="quota_error",
                raw_output=raw[:4000],
                latency_s=latency,
                error=f"codex structured error reported quota exhaustion: {err_text[:400]}",
                isolation_audit=iso_info,
                quota_hit=True,
            )
        if has_error_event:
            fk = _classify_cli_error(err_text, structured_quota_hit=False)
            return AdapterMove(
                action="lost_turn",
                failure_kind=fk,
                raw_output=raw[:4000],
                latency_s=latency,
                error=f"codex turn failed: {err_text[:400]}",
                isolation_audit=iso_info,
                quota_hit=(fk == "quota_error"),
            )
        move = parse_move_json(last_msg, raw, latency)
        move.isolation_audit = iso_info
        move.quota_hit = False
        return move
