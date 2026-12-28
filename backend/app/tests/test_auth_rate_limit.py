import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from redis.exceptions import RedisError

from app.api.routes import auth
from app.schemas.auth import LoginRequest, RegisterRequest


class _FakeResponse:
    def __init__(self):
        self.cookies = {}

    def set_cookie(self, key, value, **_kwargs):
        self.cookies[key] = value


class _FakeRedis:
    def __init__(self, *, fail=False):
        self.counts = {}
        self.last_args = None
        self.fail = fail

    def register_script(self, _lua):
        async def _run(*, keys, args):
            if self.fail:
                raise RedisError("redis down")
            self.last_args = (keys, args)
            k = keys[0]
            self.counts[k] = self.counts.get(k, 0) + 1
            return self.counts[k]

        return _run


class _FakeUsers:
    def __init__(self, existing=None):
        self.existing = existing
        self.inserted = []

    async def insert_one(self, doc):
        self.inserted.append(doc)

    async def find_one(self, _query):
        return self.existing


def _make_request(host="127.0.0.1", xff=None):
    headers = {"x-forwarded-for": xff} if xff is not None else {}
    return SimpleNamespace(
        client=SimpleNamespace(host=host),
        headers=headers,
    )


def test_register_is_rate_limited_after_five_attempts(monkeypatch):
    fake_redis = _FakeRedis()
    fake_db = SimpleNamespace(users=_FakeUsers())
    monkeypatch.setattr(auth, "get_redis", lambda: fake_redis)
    monkeypatch.setattr(auth, "get_db", lambda: fake_db)
    monkeypatch.setattr(auth, "IS_PROD", False)

    req = _make_request("10.0.0.1")
    body = RegisterRequest(company_name="Acme", email="a@example.com", password="password123")

    for _ in range(5):
        auth_res = _FakeResponse()
        out = asyncio.run(auth.register(body, req, auth_res))
        assert out.email == "a@example.com"

    with pytest.raises(HTTPException) as exc:
        asyncio.run(auth.register(body, req, _FakeResponse()))
    assert exc.value.status_code == 429
    assert fake_redis.last_args == (["rl:register:10.0.0.1"], [900])


def test_login_is_rate_limited_after_ten_attempts(monkeypatch):
    fake_redis = _FakeRedis()
    fake_db = SimpleNamespace(users=_FakeUsers(existing=None))
    monkeypatch.setattr(auth, "get_redis", lambda: fake_redis)
    monkeypatch.setattr(auth, "get_db", lambda: fake_db)
    monkeypatch.setattr(auth, "IS_PROD", False)

    req = _make_request("10.0.0.2")
    body = LoginRequest(email="a@example.com", password="wrong")

    for _ in range(10):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(auth.login(body, req, _FakeResponse()))
        assert exc.value.status_code == 401

    with pytest.raises(HTTPException) as exc:
        asyncio.run(auth.login(body, req, _FakeResponse()))
    assert exc.value.status_code == 429
    assert fake_redis.last_args == (["rl:login:10.0.0.2"], [900])


def test_auth_rate_limit_fails_closed_on_redis_error(monkeypatch):
    monkeypatch.setattr(auth, "get_redis", lambda: _FakeRedis(fail=True))
    monkeypatch.setattr(auth, "IS_PROD", False)

    with pytest.raises(HTTPException) as exc:
        asyncio.run(auth._limit_auth_attempts(_make_request(), "login"))
    assert exc.value.status_code == 503


def test_client_ip_uses_rightmost_xff_only_in_prod(monkeypatch):
    req = _make_request("10.0.0.99", xff="1.1.1.1, 203.0.113.5")
    monkeypatch.setattr(auth, "IS_PROD", False)
    assert auth._client_ip(req) == "10.0.0.99"

    monkeypatch.setattr(auth, "IS_PROD", True)
    assert auth._client_ip(req) == "203.0.113.5"
