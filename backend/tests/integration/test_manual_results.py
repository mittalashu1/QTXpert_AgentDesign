"""Results that a person records for the manual cases of a plan."""
import pytest
from sqlalchemy import select

from app.database.models.execution_plan import ExecutionPlan, ExecutionPlanCase
from app.database.models.test_case import TestCase as DesignCase


@pytest.fixture
async def manual_plan(world):
    """A plan whose first case is manual and whose second is automated."""
    async with world.sessions() as db:
        sources = (await db.scalars(select(DesignCase).where(DesignCase.generation_run_id == world.design.id))).all()
        plan = ExecutionPlan(project_id=world.project.id, created_by_id=world.user.id, name="Plan")
        db.add(plan)
        await db.flush()
        cases = [
            ExecutionPlanCase(
                plan_id=plan.id, source_test_case_id=source.id, selection_order=index, selected=True,
                execution_mode="manual" if index == 0 else "automated", test_case_key=source.test_case_key,
                test_type="functional", scenario="Scenario", objective="Objective", priority="medium",
                severity="major", steps=["Open the page"], expected_result="Result",
            )
            for index, source in enumerate(sources)
        ]
        db.add_all(cases)
        await db.commit()
        return f"/api/v1/execution-plans/{plan.id}", str(cases[0].id), str(cases[1].id)


async def test_each_save_is_a_finished_run_in_the_reports(world, manual_plan):
    plan, manual, _ = manual_plan
    first = await world.client.post(f"{plan}/manual-results", json={
        "results": [{"case_id": manual, "status": "failed", "note": "The button did nothing."}],
    })
    assert first.status_code == 201, first.text
    second = await world.client.post(f"{plan}/manual-results", json={"results": [{"case_id": manual, "status": "passed"}]})
    assert second.status_code == 201, second.text

    runs = (await world.client.get("/api/v1/executions", params={"project_id": str(world.project.id)})).json()
    by_id = {run["id"]: run for run in runs}
    failed, passed = by_id[first.json()["id"]], by_id[second.json()["id"]]
    assert (failed["status"], failed["provider"], failed["total_tests"], failed["failed_tests"]) == ("completed", "manual", 1, 1)
    assert failed["results"][0]["error_message"] == "The button did nothing."
    assert (passed["passed_tests"], passed["results"][0]["status"]) == (1, "passed")

    rerun = await world.client.post(f"{plan}/rerun", json={"source_execution_id": first.json()["id"]})
    assert rerun.status_code == 409 and "recorded by a person" in rerun.json()["detail"]


async def test_unusable_manual_results_are_refused(world, manual_plan):
    plan, manual, automated = manual_plan
    for results, code, reason in [
        ([{"case_id": manual, "status": "failed", "note": " "}], 422, "Add a note"),
        ([{"case_id": automated, "status": "passed"}], 409, "Manual review"),
        ([{"case_id": manual, "status": "passed"}] * 2, 422, "one result"),
    ]:
        response = await world.client.post(f"{plan}/manual-results", json={"results": results})
        assert response.status_code == code and reason in response.json()["detail"], response.text
