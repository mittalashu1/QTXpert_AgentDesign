import asyncio
from types import SimpleNamespace

import pytest

from app.services import object_storage
from app.services.object_storage import ObjectStorageService, close_object_storage


class Client:
    opened = closed = failing = 0

    def client(self, **kwargs):
        return self

    async def __aenter__(self):
        await asyncio.sleep(0)
        if type(self).failing:
            type(self).failing -= 1
            raise ConnectionError("No connection")
        type(self).opened += 1
        return self

    async def __aexit__(self, *error):
        type(self).closed += 1

    async def head_object(self, **kwargs):
        return kwargs


@pytest.mark.asyncio
async def test_transfers_share_one_connection_and_a_failed_one_is_opened_again(monkeypatch):
    monkeypatch.setattr(object_storage.aioboto3, "Session", Client)
    monkeypatch.setattr(Client, "opened", 0)
    monkeypatch.setattr(Client, "closed", 0)
    monkeypatch.setattr(Client, "failing", 1)

    def storage(key="key"):
        return ObjectStorageService(SimpleNamespace(
            OBJECT_STORAGE_BUCKET="files", OBJECT_STORAGE_ACCESS_KEY_ID=key, OBJECT_STORAGE_SECRET_ACCESS_KEY="secret",
        ))

    with pytest.raises(ConnectionError):
        await storage().head("a")

    found = await asyncio.gather(*[storage().head(name) for name in "abc"])
    assert [item["Key"] for item in found] == ["a", "b", "c"]
    assert Client.opened == 1

    await storage("another key").head("a")
    assert Client.opened == 2

    await close_object_storage()
    assert Client.closed == 2
