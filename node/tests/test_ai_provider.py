"""Opt-in OpenAI-compatible / DeepSeek AI provider: default anthropic path preserved, fail-closed config and URL
validation, privacy notice gate, mocked httpx.post success & failure handling, secret scrubbing, and aicost budget cap."""
import json
import os
import sys
import tempfile
import types
from contextlib import contextmanager

os.environ["PB_DB"] = os.path.join(tempfile.mkdtemp(), "ai_provider.sqlite")
os.environ["PB_SECRET"] = "test"
for _k in (
    "ANTHROPIC_API_KEY",
    "PB_AI_PROVIDER",
    "PB_AI_BASE_URL",
    "PB_AI_API_KEY",
    "PB_TALK_MODEL",
    "PB_AI_PRIVACY_NOTICE_UPDATED",
    "PB_TALK",
):
    os.environ.pop(_k, None)
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import httpx  # noqa: E402
from publicbank import aicost, db, interview  # noqa: E402

con = db.connect()
db.migrate(con)

TEST_SECRET = "sk-test-secret-do-not-leak-998877"


@contextmanager
def env(**updates):
    keys = (
        "ANTHROPIC_API_KEY",
        "PB_AI_PROVIDER",
        "PB_AI_BASE_URL",
        "PB_AI_API_KEY",
        "PB_TALK_MODEL",
        "PB_AI_PRIVACY_NOTICE_UPDATED",
        "PB_TALK",
    )
    saved = {k: os.environ.get(k) for k in set(keys) | set(updates)}
    try:
        for k in keys:
            os.environ.pop(k, None)
        for k, v in updates.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _assert_unavailable(fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except interview.Unavailable as exc:
        return exc
    raise AssertionError("expected interview.Unavailable")


# ---------------------------------------------------------------------------
# 1. Default anthropic provider unchanged
# ---------------------------------------------------------------------------
with env():
    assert not interview.available()
    assert interview._turn_model() == interview.TURN_MODEL

with env(PB_AI_PROVIDER="", ANTHROPIC_API_KEY="sk-ant-test"):
    assert interview.available()
    assert interview._turn_model() == interview.TURN_MODEL

with env(PB_AI_PROVIDER="anthropic", ANTHROPIC_API_KEY="sk-ant-test", PB_TALK_MODEL="claude-sonnet-5-5"):
    assert interview.available()
    assert interview._turn_model() == "claude-sonnet-5-5"

    fake_calls = []

    class _FakeMessages:
        def create(self, **kw):
            fake_calls.append(kw)
            if kw["messages"][0]["content"] == "refuse":
                return types.SimpleNamespace(stop_reason="refusal", content=[], usage=None)
            return types.SimpleNamespace(
                stop_reason="end_turn",
                content=[types.SimpleNamespace(type="text", text='{"ok": true}')],
                usage=types.SimpleNamespace(input_tokens=10, output_tokens=5),
            )

    class _FakeAnthropic:
        def __init__(self):
            self.beta = types.SimpleNamespace(messages=_FakeMessages())

    orig_ant = sys.modules.get("anthropic")
    sys.modules["anthropic"] = types.SimpleNamespace(Anthropic=_FakeAnthropic)
    try:
        out = interview._call("claude-sonnet-5-5", "sys", [{"role": "user", "content": "hi"}], 50)
        assert out == '{"ok": true}'
        assert interview.last_usage == (10, 5)
        assert fake_calls[0]["model"] == "claude-sonnet-5-5"
        exc = _assert_unavailable(interview._call, "claude-sonnet-5-5", "sys", [{"role": "user", "content": "refuse"}], 50)
        assert str(exc) == "declined"
    finally:
        if orig_ant is None:
            sys.modules.pop("anthropic", None)
        else:
            sys.modules["anthropic"] = orig_ant

# ---------------------------------------------------------------------------
# 2. Unknown provider fails closed
# ---------------------------------------------------------------------------
for bad_prov in ("unknown", "deepseek", "openai", "bedrock"):
    with env(
        PB_AI_PROVIDER=bad_prov,
        ANTHROPIC_API_KEY="sk-ant-test",
        PB_AI_BASE_URL="https://api.deepseek.com",
        PB_AI_API_KEY=TEST_SECRET,
        PB_TALK_MODEL="deepseek-chat",
        PB_AI_PRIVACY_NOTICE_UPDATED="1",
    ):
        assert not interview.available()
        exc = _assert_unavailable(interview._call, "deepseek-chat", "sys", [{"role": "user", "content": "hi"}], 50)
        assert str(exc) == "unsupported_provider"

# ---------------------------------------------------------------------------
# 3. openai_compat fail-closed validation (missing vars, privacy gate, bad URLs)
# ---------------------------------------------------------------------------
valid_compat = dict(
    PB_AI_PROVIDER="openai_compat",
    PB_AI_BASE_URL="https://api.deepseek.com",
    PB_AI_API_KEY=TEST_SECRET,
    PB_TALK_MODEL="deepseek-chat",
    PB_AI_PRIVACY_NOTICE_UPDATED="1",
)

with env(**valid_compat):
    assert interview.available()
    assert interview._turn_model() == "deepseek-chat"

# Missing each required var individually -> fail closed
for missing in ("PB_AI_BASE_URL", "PB_AI_API_KEY", "PB_TALK_MODEL", "PB_AI_PRIVACY_NOTICE_UPDATED"):
    cfg = dict(valid_compat)
    cfg.pop(missing)
    with env(**cfg):
        assert not interview.available(), f"expected unavailable when {missing} missing"
        if missing == "PB_TALK_MODEL":
            assert interview._turn_model() == ""
        _assert_unavailable(interview._call, "deepseek-chat", "sys", [{"role": "user", "content": "hi"}], 50)

# Privacy notice must be exactly "1"
for bad_notice in ("0", "true", "yes", ""):
    with env(**(valid_compat | {"PB_AI_PRIVACY_NOTICE_UPDATED": bad_notice})):
        assert not interview.available()

# Non-HTTPS remote URLs & spoofed localhost hostnames must be refused
for bad_url in (
    "http://api.deepseek.com",
    "http://example.com/v1",
    "http://localhost.evil.com",
    "http://localhost.evil.com:8080/v1",
    "http://127.0.0.1.evil.com",
    "ftp://api.deepseek.com",
    "https://",
    "not-a-url",
    "",
):
    with env(**(valid_compat | {"PB_AI_BASE_URL": bad_url})):
        assert not interview.available(), f"expected invalid url refused: {bad_url!r}"
        _assert_unavailable(interview._call, "deepseek-chat", "sys", [{"role": "user", "content": "hi"}], 50)

# Valid HTTPS and local dev URLs accepted
for good_url in (
    "https://api.deepseek.com",
    "https://api.deepseek.com/v1/",
    "http://localhost:8080/v1",
    "http://127.0.0.1:8000",
):
    with env(**(valid_compat | {"PB_AI_BASE_URL": good_url})):
        assert interview.available(), f"expected valid url accepted: {good_url!r}"

# ---------------------------------------------------------------------------
# 4. Mocked openai_compat success -> payload, tokens, cost in ai_calls, no secret leak
# ---------------------------------------------------------------------------
http_calls = []
orig_post = httpx.post


def _mock_post_ok(url, headers=None, json=None, timeout=None, **kw):
    http_calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
    return httpx.Response(
        200,
        request=httpx.Request("POST", url),
        json={
            "choices": [{"message": {"content": '{"say": "Tell me more about your shop."}'}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
        },
    )


try:
    httpx.post = _mock_post_ok
    with env(**(valid_compat | {"PB_AI_BASE_URL": "https://api.deepseek.com/v1/", "PB_TALK": "1"})):
        assert interview.enabled(con)
        res = interview._ask(
            con,
            "rehearse_follow",
            "ref_1",
            interview._turn_model(),
            "You help a shop.",
            [{"role": "user", "content": "We print labels"}],
            220,
        )
        assert res == {"say": "Tell me more about your shop."}
finally:
    httpx.post = orig_post

assert len(http_calls) == 1
call = http_calls[0]
assert call["url"] == "https://api.deepseek.com/v1/chat/completions"
assert call["timeout"] == 30.0
assert call["headers"] == {"Authorization": f"Bearer {TEST_SECRET}"}
assert call["json"] == {
    "model": "deepseek-chat",
    "max_tokens": 220,
    "messages": [
        {"role": "system", "content": "You help a shop."},
        {"role": "user", "content": "We print labels"},
    ],
}

logged = db.rows(con.execute("SELECT * FROM ai_calls ORDER BY created_at").fetchall())
assert len(logged) == 1
row0 = logged[0]
assert row0["model"] == "deepseek-chat"
assert row0["ok"] == 1
assert row0["tokens_in"] == 1000 and row0["tokens_out"] == 500
assert row0["estimated"] == 0
# 1000 * 0.28 + 500 * 0.42 = 280 + 210 = 490 micros
assert row0["micros"] == 490
assert TEST_SECRET not in row0["request"] and TEST_SECRET not in row0["response"]
assert "Authorization" not in row0["request"] and "Authorization" not in row0["response"]

# ---------------------------------------------------------------------------
# 5. Pricing defaults, missing usage fallback, and $25 budget cap on unpriced model
# ---------------------------------------------------------------------------
assert aicost.price("deepseek-chat") == (0.28, 0.42)
assert aicost.price("deepseek-reasoner") == (0.55, 2.19)
assert aicost.price("deepseek-v3") == (0.28, 0.42)
assert aicost.price("unpriced-local-70b") == max(aicost.PRICES.values()) == (4.0, 20.0)


def _mock_post_no_usage(url, headers=None, json=None, timeout=None, **kw):
    return httpx.Response(
        200,
        request=httpx.Request("POST", url),
        json={"choices": [{"message": {"content": '{"ok": 1}'}}]},
    )


try:
    httpx.post = _mock_post_no_usage
    with env(**valid_compat):
        out = interview._ask(con, "probe", "ref_est", "deepseek-chat", "sys", [{"role": "user", "content": "hi"}], 64)
        assert out == {"ok": 1}
finally:
    httpx.post = orig_post

est_row = db.row(con.execute("SELECT * FROM ai_calls WHERE ref='ref_est'").fetchone())
assert est_row["estimated"] == 1 and est_row["ok"] == 1

# Unpriced model priced at max rate (4.0, 20.0) -> hits $25 aicost.over cap and blocks subsequent calls
unpriced_calls = 0


def _mock_post_unpriced(url, headers=None, json=None, timeout=None, **kw):
    global unpriced_calls
    unpriced_calls += 1
    return httpx.Response(
        200,
        request=httpx.Request("POST", url),
        json={
            "choices": [{"message": {"content": '{"say": "counted"}'}}],
            "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 1_050_000},
        },
    )


try:
    httpx.post = _mock_post_unpriced
    with env(**(valid_compat | {"PB_TALK_MODEL": "unpriced-open-model", "PB_TALK": "1"})):
        assert not aicost.over(con)
        res = interview._ask(con, "probe", "ref_cap", interview._turn_model(), "sys", [{"role": "user", "content": "hi"}], 100)
        assert res == {"say": "counted"}
        assert unpriced_calls == 1
        assert aicost.spent(con) >= 25.0
        assert aicost.over(con)
        assert not interview.enabled(con)
        exc = _assert_unavailable(
            interview._ask, con, "probe", "ref_cap2", interview._turn_model(), "sys", [{"role": "user", "content": "hi"}], 100
        )
        assert str(exc) == "budget"
        assert unpriced_calls == 1
finally:
    httpx.post = orig_post

# ---------------------------------------------------------------------------
# 6. Mocked 4xx / 5xx / timeout / empty / malformed responses scrub secret
# ---------------------------------------------------------------------------
with db.tx(con):
    con.execute("DELETE FROM ai_calls")
assert not aicost.over(con)

failure_cases = [
    ("http_401", lambda url, **kw: httpx.Response(401, request=httpx.Request("POST", url), text=f"bad key {TEST_SECRET}")),
    ("http_429", lambda url, **kw: httpx.Response(429, request=httpx.Request("POST", url), text=f"rate limit Bearer {TEST_SECRET}")),
    ("http_502", lambda url, **kw: httpx.Response(502, request=httpx.Request("POST", url), text="bad gateway")),
    ("timeout", lambda url, **kw: (_ for _ in ()).throw(httpx.ReadTimeout(f"timeout with Bearer {TEST_SECRET}"))),
    ("conn_err", lambda url, **kw: (_ for _ in ()).throw(httpx.ConnectError(f"conn err {TEST_SECRET}"))),
    ("empty_choices", lambda url, **kw: httpx.Response(200, request=httpx.Request("POST", url), json={"choices": []})),
    ("empty_content", lambda url, **kw: httpx.Response(200, request=httpx.Request("POST", url), json={"choices": [{"message": {"content": "   "}}]})),
    ("missing_msg", lambda url, **kw: httpx.Response(200, request=httpx.Request("POST", url), json={"choices": [{}]})),
    ("bad_json", lambda url, **kw: httpx.Response(200, request=httpx.Request("POST", url), content=b"not-json")),
]

for label, fn in failure_cases:
    try:
        httpx.post = fn
        with env(**valid_compat):
            exc = _assert_unavailable(
                interview._ask, con, "fail_test", f"ref_{label}", "deepseek-chat", "sys", [{"role": "user", "content": "hi"}], 64
            )
            assert TEST_SECRET not in str(exc), f"secret leaked in exception for {label}"
            assert "Authorization" not in str(exc) and "Bearer" not in str(exc)
    finally:
        httpx.post = orig_post

all_rows = db.rows(con.execute("SELECT * FROM ai_calls").fetchall())
assert len(all_rows) == len(failure_cases)
for r in all_rows:
    assert r["ok"] == 0
    assert TEST_SECRET not in r["request"] and TEST_SECRET not in r["response"]
    assert "Authorization" not in r["request"] and "Authorization" not in r["response"]

# Also verify PB_AI_PRICES override works cleanly when loaded from env
override_json = json.dumps({"custom-ds": [0.15, 0.30]})
with env(PB_AI_PRICES=override_json):
    import importlib
    orig_prices = dict(aicost.PRICES)
    try:
        importlib.reload(aicost)
        assert aicost.price("custom-ds-v1") == (0.15, 0.30)
        assert aicost.price("deepseek-chat") == (0.28, 0.42)
    finally:
        aicost.PRICES = orig_prices

print("ok: test_ai_provider")
