from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.middleware import RateLimitMiddleware, SecurityHeadersMiddleware, client_ip
from app.auth.jwt import create_token
from app.config import Settings


def _client(settings):
    app = FastAPI()
    app.add_middleware(RateLimitMiddleware, settings=settings)
    app.add_middleware(SecurityHeadersMiddleware, settings=settings)

    @app.get("/api/v1/history")
    async def history():
        return []

    return TestClient(app)


def test_each_signed_in_person_has_their_own_allowance():
    settings = Settings(JWT_SECRET="synthetic-rate-limit-key-000000000", RATE_LIMIT_PER_MINUTE=2)

    with _client(settings) as client:
        def statuses(token):
            headers = {"Authorization": f"Bearer {token}"}
            return [client.get("/api/v1/history", headers=headers).status_code for _ in range(3)]

        assert statuses(create_token(settings, "first", "access", 0)) == [200, 200, 429]
        assert statuses(create_token(settings, "second", "access", 0)) == [200, 200, 429]
        # Made-up tokens share the allowance of their address.
        assert statuses("made-up-one") == [200, 200, 429]
        assert statuses("made-up-two") == [429, 429, 429]


def test_client_address_header_is_trusted_only_behind_the_render_proxy():
    request = SimpleNamespace(headers={"cf-connecting-ip": "203.0.113.9"}, client=SimpleNamespace(host="10.0.0.1"))

    assert client_ip(request, Settings(RENDER=True)) == "203.0.113.9"
    assert client_ip(request, Settings(RENDER=False)) == "10.0.0.1"


def test_answers_carry_security_headers():
    with _client(Settings()) as client:
        headers = client.get("/api/v1/history").headers

    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-frame-options"] == "DENY"
