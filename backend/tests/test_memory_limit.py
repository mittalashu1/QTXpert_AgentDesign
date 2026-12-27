import asyncio
import subprocess
import sys

import pytest

from app.config import Settings
from app.llm import factory
from app.llm.base import LLMProviderError
from app.services import autopilot_web
from app.services.memory_limit import memory_used_share


@pytest.mark.parametrize("files, expected", [
    ({"memory.max": "1000\n", "memory.stat": "anon 700\nfile 250\nshmem 50\n"}, 0.75),
    ({"memory.max": "1000\n", "memory.stat": "anon 700\nshmem 50\nkernel 90\nslab_reclaimable 40\n"}, 0.8),
    ({"memory.max": "max\n", "memory.stat": "anon 700\nshmem 50\n"}, None),
    ({"memory/memory.limit_in_bytes": "1000\n", "memory/memory.stat": "cache 9\ntotal_rss 400\ntotal_shmem 100\n"}, 0.5),
    ({"memory/memory.limit_in_bytes": str(2**63 - 4096), "memory/memory.stat": "total_rss 4\ntotal_shmem 1\n"}, None),
    ({}, None),
])
def test_only_memory_that_cannot_be_reclaimed_counts(tmp_path, files, expected):
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
    assert memory_used_share(tmp_path) == expected


@pytest.mark.asyncio
async def test_a_crawl_ends_before_the_server_runs_out_of_memory(monkeypatch):
    started, ended = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(autopilot_web, "memory_used_share", lambda: 0.95 if started.is_set() else 0.1)

    async def crawl():
        started.set()
        try:
            await asyncio.sleep(60)
        finally:
            ended.set()

    reason = await autopilot_web._finish_by(crawl(), deadline=float("inf"))

    assert reason == autopilot_web._CRAWL_LOW_MEMORY
    assert ended.is_set()


@pytest.mark.asyncio
async def test_a_crawl_does_not_start_on_a_server_without_memory(monkeypatch):
    monkeypatch.setattr(autopilot_web, "memory_used_share", lambda: 0.95)
    started = asyncio.Event()

    async def crawl():
        started.set()

    # A crawl this quick is over before the first look at the memory while it runs.
    assert await autopilot_web._finish_by(crawl(), deadline=float("inf")) == autopilot_web._CRAWL_LOW_MEMORY
    assert not started.is_set()


def test_the_server_starts_without_the_model_libraries():
    code = (
        "import sys, app.main; "
        "print([name for name in ('google.generativeai', 'langgraph', 'anthropic') if name in sys.modules])"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert result.stdout.strip().splitlines()[-1] == "[]"


@pytest.mark.parametrize("name", ["openai", "azure_openai", "anthropic", "gemini", "bedrock"])
def test_every_model_provider_still_loads_on_first_use(name):
    without_keys = Settings(**{field: None for field in (
        "OPENAI_API_KEY", "AZURE_OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY", "AWS_ACCESS_KEY_ID",
    )})
    with pytest.raises(LLMProviderError, match="must be set"):
        factory._REGISTRY[name](without_keys)
