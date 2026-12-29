"""Per-case diagnostic events. The verifier never sends these back to the agent."""

import time

from app.agent.diagnostics import exception_reason, excerpt
from app.agent.diagnostics import test_evidence as summarize


class CaseTrace:
    def __init__(self, commit):
        self.stage = "prepare"
        self.start = time.monotonic()
        self.events = [{"event": "case_start", "commit": commit}]
        self.parts = []
        self.model = None

    def add(self, event, **fields):
        self.events.append(
            {
                "event": event,
                "case_ms": round((time.monotonic() - self.start) * 1000),
                **fields,
            }
        )

    def test(self, stage, result):
        self.stage = stage
        self.add("test_result", **summarize(stage, result))

    async def record(self, event, payload):
        if event == "node_start":
            self.stage = payload["node"]
        elif event == "llm_chunk":
            self.model = payload["model"]
            self.parts.append(payload["content"])
            return
        elif event == "patch_rejected":
            payload = {**payload, "output_excerpt": excerpt("".join(self.parts))}
        if event == "node_done":
            self.parts.clear()
            self.model = None
        if event in {
            "node_start",
            "node_done",
            "model_usage",
            "prompt_context",
            "source_read",
            "source_read_failed",
            "patch_rejected",
            "patch_generated",
            "context_gathered",
            "sandbox_result",
            "repro_baseline",
            "repro_candidate",
        }:
            self.add(
                event,
                **{
                    k: excerpt(v) if isinstance(v, str) else v
                    for k, v in payload.items()
                    if k != "task_id"
                },
            )

    def error(self, exc):
        self.add(
            "exception",
            stage=self.stage,
            reason=exception_reason(exc),
            model=self.model,
            output_chars=sum(map(len, self.parts)),
            output_excerpt=excerpt("".join(self.parts)),
        )

    def finish(self, result):
        checks = [e for e in self.events if e["event"] == "sandbox_result"]
        self.add(
            "case_end",
            status=result.status,
            attribution=result.attribution,
            self_green_heldout_failed=bool(
                checks
                and checks[-1]["all_passed"]
                and result.status == "VERIFICATION_FAILED"
            ),
        )
        result.test_log_excerpt = excerpt(result.test_log_excerpt or "", 2000)
        result.patch_events = self.events
        return result
