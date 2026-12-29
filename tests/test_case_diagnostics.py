from types import SimpleNamespace

import pytest

from app.agent.reproduction import build_test
from eval.case_trace import CaseTrace


@pytest.mark.parametrize(
    "body,reason",
    [
        ("NONE", "model_abstained"),
        ("", "empty_output"),
        ("def test_issue(self):\n    self.assertTrue(x)", "unexpected_wrapper"),
        ("assert x", "bare_assert"),
        ("x = 1", "missing_final_assertion"),
        ("self.assertEqual(1, 2)", "constant_or_missing_arguments"),
    ],
)
def test_repro_rejection_reason(body, reason):
    with pytest.raises(ValueError, match=reason):
        build_test(body, True)


@pytest.mark.asyncio
async def test_rejected_stream_is_bounded_and_not_kept_across_nodes():
    trace = CaseTrace("sha")
    await trace.record("node_start", {"node": "generate"})
    await trace.record(
        "llm_chunk", {"model": "m", "content": "token=private " + "a" * 800 + " end"}
    )
    await trace.record("model_usage", {"model": "m"})
    await trace.record("patch_rejected", {"reason": "no match"})
    snippet = trace.events[-1]["output_excerpt"]
    assert len(snippet) <= 600 and "private" not in snippet and snippet.endswith(" end")
    assert all(e["event"] != "llm_chunk" for e in trace.events)
    await trace.record("node_done", {})
    trace.error(TimeoutError())
    assert trace.events[-1]["reason"] == "timeout"
    assert trace.events[-1]["output_chars"] == 0


@pytest.mark.asyncio
async def test_independent_evidence_and_last_attempt():
    trace = CaseTrace("sha")
    failed = SimpleNamespace(
        exit_code=1,
        passed=0,
        failed=1,
        errors=0,
        total=1,
        timed_out=False,
        duration_ms=42,
        all_passed=False,
        truncated_output="FAIL: test_issue\nAssertionError: missing",
    )
    trace.test("baseline", failed)
    for passed in (False, True):
        await trace.record("sandbox_result", {"all_passed": passed})
    trace.test("heldout", failed)
    result = trace.finish(
        SimpleNamespace(
            status="VERIFICATION_FAILED",
            attribution="test",
            test_log_excerpt="password=private",
        )
    )
    assert "private" not in result.test_log_excerpt
    assert [e["stage"] for e in result.patch_events if e["event"] == "test_result"] == [
        "baseline",
        "heldout",
    ]
    assert result.patch_events[-1]["self_green_heldout_failed"]
