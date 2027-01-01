"""A quick check: the most important cases first, within a time limit."""
from __future__ import annotations

from app.schemas.autopilot import AutopilotSuiteResult, QTXTestIR
from app.services.autopilot_main_jobs import is_main_job


def quick_check_order(test: QTXTestIR) -> tuple[bool, int]:
    """What matters most first, since a quick check can end before the last case."""
    rank = {"critical": 0, "high": 1, "medium": 2, "low": 3}[test.priority]
    if test.web_journey_id or is_main_job(test.test_id):
        rank = 0
    elif test.runtime_prompt_id:
        # Answers such as Allow open the way for the cases that follow. A refusal is a case of its own.
        rank = 3 if any(step.action == "prompt_choice" and step.assertion == "deny" for step in test.steps) else -1
    elif test.bucket == "accessibility":
        rank = 3
    return test.readiness != "executable", rank


def ended_on_time(result: AutopilotSuiteResult, left: int, minutes: int | None) -> AutopilotSuiteResult:
    """Close a quick check at its limit. The cases that did not start belong to a full run."""
    problems = result.failed_count or result.skipped_count
    return result.model_copy(update={
        "status": (
            "partial" if result.passed_count and problems else "passed" if result.passed_count
            else "failed" if result.failed_count else "blocked"
        ),
        "selected_count": max(0, result.selected_count - left), "remaining_count": 0, "unstarted_test_ids": [],
        "left_for_full_run": left, "time_limit_minutes": minutes,
    })
