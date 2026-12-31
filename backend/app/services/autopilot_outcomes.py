"""Summarize completed runtime evidence without inferring product outcomes."""

from app.schemas.autopilot import AutopilotSuiteResult


def with_execution_evidence(suite: AutopilotSuiteResult) -> AutopilotSuiteResult:
    """Keep auditable coverage and session counters in each run snapshot."""
    counts = {
        "observed_actions": 0,
        "sign_in_submissions": 0,
        "sign_in_replays": 0,
        "reused_sign_in_cases": 0,
        "application_resets": 0,
        "phone_sessions": 0,
    }
    cases = []
    for case in suite.tests:
        evidence = case.evidence
        actions = evidence.get("actions") or []
        mechanisms = {action.get("mechanism") for action in actions}
        replayed_sign_in = evidence.get("sign_in_replayed") or any(
            hop.get("authentication_replayed") == "true" for hop in evidence.get("setup_navigation") or []
        )
        counts["observed_actions"] += sum(action.get("action") != "sign_in_submitted" for action in actions)
        counts["sign_in_submissions"] += sum(action.get("action") == "sign_in_submitted" for action in actions)
        counts["sign_in_replays"] += bool(replayed_sign_in)
        counts["reused_sign_in_cases"] += bool(evidence.get("authenticated_session_reused"))
        counts["application_resets"] += bool(evidence.get("application_reset"))
        counts["phone_sessions"] += bool(evidence.get("phone_session_started"))

        submitted = any(action.get("transaction_submission_attempted") for action in actions)
        confirmed = False
        if submitted:
            first_submit = next(index for index, action in enumerate(actions) if action.get("transaction_submission_attempted"))
            confirmed = any(
                action.get("mechanism") == "business_confirmed_visible_text"
                for action in actions[first_submit + 1:]
            )
        field_observed = bool(evidence.get("field_validation_observed")) or bool(mechanisms & {
            "observed_valid_field_value", "observed_validation_feedback", "observed_length_limit",
        })
        level = None
        if submitted:
            level = "confirmed" if confirmed else "submitted"
        elif field_observed:
            level = "validated"
        elif actions or (evidence.get("status_code") is not None and evidence.get("url")):
            level = "reached"
        cases.append(case.model_copy(update={"coverage_level": level}))
    return suite.model_copy(update={"tests": cases, "execution_counts": counts})
