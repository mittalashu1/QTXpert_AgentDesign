"""Test Design must cover every numbered requirement, or say which ones it missed."""
import json
import os
import re
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import get_settings
from app.database.models.project import Project
from app.database.models.requirement import Requirement, RequirementSource
from app.database.models.test_case import Priority, RiskLevel, Severity
from app.database.models.user import User, UserRole
from app.llm.base import LLMProvider, LLMResponse
from app.services import test_generation_service as generation
from app.services.requirement_coverage import (
    NumberedRequirement,
    case_fingerprint,
    group_requirements,
    split_numbered_requirements,
    uncovered_requirements,
)

DOCUMENT = "# Bank\nCurrency: whole dollars.\n\n" + "\n\n".join(
    f"## REQ-{number:02d} Rule {number}\n- The app follows rule {number}." for number in range(1, 11)
)


def test_numbered_requirements_keep_their_text_and_shared_context():
    shared, items = split_numbered_requirements(DOCUMENT)
    assert shared == "# Bank\nCurrency: whole dollars."
    assert [item.id for item in items] == [f"REQ-{number:02d}" for number in range(1, 11)]
    assert items[0].text.endswith("The app follows rule 1.")
    assert items[0].title == "REQ-01 Rule 1"
    assert items[0].rule_count == 1


@pytest.mark.parametrize("line", ["REQ-{n}: rule", "- **REQ-{n}** rule", "| REQ-{n} | rule |", "### REQ-{n} rule", "US{n} rule", "BR-PAY-{n} rule"])
def test_common_requirement_styles_are_recognized(line):
    text = "\n".join(line.format(n=number) for number in range(1, 5))
    assert len(split_numbered_requirements(text)[1]) == 4


def test_plain_text_and_a_stray_code_are_not_treated_as_numbered():
    for text in ("", "The user signs in and pays.", "ISO-27001 applies.\nPCI-4 applies.\nThe user pays."):
        assert split_numbered_requirements(text) == (text, [])


def test_acceptance_criteria_stay_inside_their_requirement():
    text = "\n".join(f"REQ-{n} rule\nAC-{n} check\nAC-{n}0 check" for n in range(1, 5))
    items = split_numbered_requirements(text)[1]
    assert [item.id for item in items] == ["REQ-1", "REQ-2", "REQ-3", "REQ-4"]
    assert "AC-20 check" in items[1].text


def test_a_second_family_after_the_first_is_also_tracked():
    text = "\n".join([f"FR-{n} rule" for n in range(1, 4)] + [f"NFR-{n} rule" for n in range(1, 4)])
    assert len(split_numbered_requirements(text)[1]) == 6


def test_large_documents_stay_within_the_batch_limit():
    items = [NumberedRequirement(f"REQ-{n}", "x") for n in range(100)]
    groups = group_requirements(items)
    assert len(groups) <= 12
    assert sum(groups, []) == items


def test_uncovered_requirements_ignore_id_formatting():
    items = split_numbered_requirements(DOCUMENT)[1][:3]
    assert [item.id for item in uncovered_requirements(items, ["req 1: sign in", None, "REQ_003"])] == ["REQ-02"]
    # REQ-10 is not REQ-1.
    assert len(uncovered_requirements(items, ["REQ-10"])) == 3


@pytest.mark.parametrize(("enum_cls", "raw", "expected"), [
    (Priority, "P1", Priority.HIGH),
    (Priority, "Blocker", Priority.CRITICAL),
    (Priority, "high", Priority.HIGH),
    (Severity, "High", Severity.MAJOR),
    (Severity, "low", Severity.TRIVIAL),
    (Severity, "critical", Severity.CRITICAL),
    (RiskLevel, "Critical", RiskLevel.HIGH),
])
def test_other_names_for_a_level_are_not_lost(enum_cls, raw, expected):
    assert generation._coerce_enum(enum_cls, raw, None) is expected


def test_an_unknown_level_gets_the_default():
    assert generation._coerce_enum(Priority, "whenever", Priority.MEDIUM) is Priority.MEDIUM


def test_fingerprint_keeps_different_test_data_apart():
    case = {"scenario": "Send money", "steps": ["Enter amount"], "test_data": {"amount": 100}}
    assert case_fingerprint(case) == case_fingerprint({**case, "scenario": "Send  money."})
    assert case_fingerprint(case) != case_fingerprint({**case, "test_data": {"amount": -100}})


class CoverageProvider(LLMProvider):
    provider_name = "test"
    model_name = "test"

    def __init__(self, forget=(), never=()):
        self.forget, self.never, self.prompts = set(forget), set(never), []

    async def complete(self, messages, **kwargs):
        prompt = messages[1].content
        self.prompts.append(prompt)
        found = re.search(r"Write test cases only for (.+?)\. The other", prompt)
        ids = found[1].split(", ") if found else ["the source"]
        second_pass = "The first pass wrote no case" in prompt
        cases = [
            {
                "scenario": f"{key} rule", "objective": "Prove it", "steps": ["Open the app"],
                "expected_result": "It works", "requirement_traceability": key, "test_type": "negative",
            }
            for key in ids if key not in self.never and (second_pass or key not in self.forget)
        ]
        # The provider repeats its first case word for word.
        return LLMResponse(
            content=json.dumps({"summary": f"About {ids[0]}", "test_cases": cases + cases[:1]}),
            model="test", provider="test",
        )

    async def stream(self, messages, **kwargs):
        yield ""


@pytest_asyncio.fixture
async def generate(monkeypatch):
    url = os.getenv("TEST_POSTGRES_URL")
    if not url:
        pytest.skip("TEST_POSTGRES_URL is not configured")
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    owner_id, project_id = uuid4(), uuid4()
    async with sessions() as db:
        db.add(User(id=owner_id, email=f"coverage-{owner_id}@example.test", full_name="Coverage test", hashed_password="unused", role=UserRole.QA_ENGINEER))
        await db.flush()
        db.add(Project(id=project_id, name="Coverage", owner_id=owner_id))
        await db.commit()

    async def run_generation(provider, content, profile="feature"):
        monkeypatch.setattr(generation, "get_llm_provider", lambda _override: provider)
        async with sessions() as db:
            requirement = Requirement(project_id=project_id, title="Rules", raw_content=content, source=RequirementSource.DIRECT_PROMPT)
            db.add(requirement)
            await db.commit()
            service = generation.TestGenerationService(db, get_settings())
            run = await service.create_run(project_id, owner_id, [requirement.id], generation_profile=profile)
            return await service.execute(run.id, project_id, [requirement.id], owner_id, generation_profile=profile)

    yield run_generation
    async with sessions() as db:
        await db.execute(delete(Project).where(Project.id == project_id))
        await db.execute(delete(User).where(User.id == owner_id))
        await db.commit()
    await engine.dispose()


@pytest.mark.asyncio
async def test_every_requirement_gets_a_case_after_the_gap_pass(generate):
    provider = CoverageProvider(forget={"REQ-04", "REQ-08"})
    run = await generate(provider, DOCUMENT)
    assert run.status.value == "completed"
    assert run.error_message is None
    assert len(run.test_cases) == 10
    assert len({case.test_case_key for case in run.test_cases}) == 10
    assert {case.test_type.value for case in run.test_cases} == {"negative"}
    assert run.risk_analysis["requirement_coverage"] == {
        "total": 10, "covered": [f"REQ-{n:02d}" for n in range(1, 11)], "uncovered": [],
    }
    assert run.risk_analysis["duplicates_removed"] > 0
    # Four groups of up to three, then one request for the two that were missed.
    assert len(provider.prompts) == 5
    assert all("Currency: whole dollars." in prompt for prompt in provider.prompts)


@pytest.mark.asyncio
async def test_a_requirement_without_a_case_is_named(generate):
    run = await generate(CoverageProvider(never={"REQ-07"}), DOCUMENT)
    assert run.status.value == "completed"
    assert run.error_message == "No test case covers REQ-07."
    assert run.risk_analysis["requirement_coverage"]["uncovered"] == ["REQ-07"]


@pytest.mark.asyncio
async def test_long_plain_text_is_read_past_the_first_chunk(generate):
    provider = CoverageProvider()
    await generate(provider, "The user pays. " * 2000 + "The last rule.")
    assert any("The last rule." in prompt for prompt in provider.prompts)


@pytest.mark.asyncio
async def test_text_that_is_too_long_is_reported(generate):
    run = await generate(CoverageProvider(), "The user pays. " * 8000)
    assert "Only the first 96,000 of" in run.error_message
