"""Bounded, redacted evidence for debugging agent runs. Never used for scoring."""

import re

from app.agent.guardrail import SecurityGuardrail


def excerpt(text: str, limit: int = 600) -> str:
    clean = SecurityGuardrail().sanitize_untrusted_text(text).sanitized_text
    clean = re.sub(
        r"(?i)\b(api[_-]?key|token|password|secret)\b['\"]?\s*[:=]\s*['\"]?[^\s,'\"}]+",
        r"\1=[REDACTED]",
        clean,
    )
    if len(clean) <= limit:
        return clean
    half = (limit - 5) // 2
    return clean[:half] + "\n...\n" + clean[-half:]


def exception_reason(exc: Exception) -> str:
    message = str(exc).lower()
    if "finish_reason=length" in message:
        return "output_truncated"
    if "stalled" in message:
        return "stream_stalled"
    if isinstance(exc, TimeoutError) or "timeout" in message:
        return "timeout"
    if "interrupted" in message or "premature" in message:
        return "stream_interrupted"
    return type(exc).__name__


def test_evidence(stage, result):
    text = result.truncated_output or ""
    evidence = [
        s
        for s in text.splitlines()
        if re.match(
            r"^(?:FAIL:|ERROR:|[\w.]+(?:Error|Exception):|FAILED |Ran \d+ test|OK\b)", s
        )
    ]
    return {
        "stage": stage,
        "exit_code": result.exit_code,
        "passed": result.passed,
        "failed": result.failed,
        "errors": result.errors,
        "total": result.total,
        "timed_out": result.timed_out,
        "duration_ms": result.duration_ms,
        "all_passed": result.all_passed,
        "evidence": excerpt("\n".join(evidence) or text),
    }
