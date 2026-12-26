"""Opt-in OpenAI-compatible / DeepSeek AI provider: default anthropic path preserved, fail-closed config and URL
validation, privacy notice gate, mocked httpx.post success & failure handling, secret scrubbing, and aicost budget cap."""
import json
import os
import sys
import tempfile
import traceback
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
from publicbank import aicost, core, db, interview, whatsapp  # noqa: E402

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
    PB_TALK_MODEL="deepseek-v4-flash",
    PB_AI_PRIVACY_NOTICE_UPDATED="1",
)

with env(**valid_compat):
    assert interview.available()
    assert interview._turn_model() == "deepseek-v4-flash"

# Missing each required var individually -> fail closed
for missing in ("PB_AI_BASE_URL", "PB_AI_API_KEY", "PB_TALK_MODEL", "PB_AI_PRIVACY_NOTICE_UPDATED"):
    cfg = dict(valid_compat)
    cfg.pop(missing)
    with env(**cfg):
        assert not interview.available(), f"expected unavailable when {missing} missing"
        if missing == "PB_TALK_MODEL":
            assert interview._turn_model() == ""
        _assert_unavailable(interview._call, "deepseek-v4-flash", "sys", [{"role": "user", "content": "hi"}], 50)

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
    "model": "deepseek-v4-flash",
    "max_tokens": 220,
    "messages": [
        {"role": "system", "content": "You help a shop."},
        {"role": "user", "content": "We print labels"},
    ],
}

logged = db.rows(con.execute("SELECT * FROM ai_calls ORDER BY created_at").fetchall())
assert len(logged) == 1
row0 = logged[0]
assert row0["model"] == "deepseek-v4-flash"
assert row0["ok"] == 1
assert row0["tokens_in"] == 1000 and row0["tokens_out"] == 500
assert row0["estimated"] == 0
# 1000 * 0.30 + 500 * 1.20 = 300 + 600 = 900 micros
assert row0["micros"] == 900
assert TEST_SECRET not in row0["request"] and TEST_SECRET not in row0["response"]
assert "Authorization" not in row0["request"] and "Authorization" not in row0["response"]

# ---------------------------------------------------------------------------
# 5. Pricing defaults, invalid token counts, missing usage fallback, and $25 cap
# ---------------------------------------------------------------------------
assert aicost.price("deepseek-flash") == (0.30, 1.20)
assert aicost.price("deepseek-v4-flash") == (0.30, 1.20)
assert aicost.price("deepseek-v4-pro") == (1.32, 3.96)
assert aicost.price("deepseek-other") == max(aicost.PRICES.values()) == (4.0, 20.0)
assert aicost.price("deepseek-chat") == max(aicost.PRICES.values()) == (4.0, 20.0)
assert aicost.price("deepseek-reasoner") == max(aicost.PRICES.values()) == (4.0, 20.0)
assert aicost.price("deepseek-v3") == max(aicost.PRICES.values()) == (4.0, 20.0)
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
        out = interview._ask(con, "probe", "ref_est", "deepseek-v4-flash", "sys", [{"role": "user", "content": "hi"}], 64)
        assert out == {"ok": 1}
finally:
    httpx.post = orig_post

est_row = db.row(con.execute("SELECT * FROM ai_calls WHERE ref='ref_est'").fetchone())
assert est_row["estimated"] == 1 and est_row["ok"] == 1

# Negative, bool, and non-int token counts from provider -> treated as missing (estimated == 1), spent never decreases
bad_usages = [
    ("neg_in", {"prompt_tokens": -50000000, "completion_tokens": 100}),
    ("neg_out", {"prompt_tokens": 100, "completion_tokens": -50000000}),
    ("bool_true_false", {"prompt_tokens": True, "completion_tokens": False}),
    ("bool_false_int", {"prompt_tokens": False, "completion_tokens": 10}),
    ("float_in", {"prompt_tokens": 1.5, "completion_tokens": 10}),
    ("float_out", {"prompt_tokens": 10, "completion_tokens": 1.5}),
    ("str_in", {"prompt_tokens": "10", "completion_tokens": 5}),
]
for label, bad_u in bad_usages:
    before_spent = aicost.spent(con)
    try:
        httpx.post = lambda url, _u=bad_u, **kw: httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={"choices": [{"message": {"content": '{"ok": 1}'}}], "usage": _u},
        )
        with env(**valid_compat):
            out = interview._ask(con, "probe", f"ref_{label}", "deepseek-v4-flash", "sys", [{"role": "user", "content": "hi"}], 64)
            assert out == {"ok": 1}
    finally:
        httpx.post = orig_post
    bad_row = db.row(con.execute("SELECT * FROM ai_calls WHERE ref=?", (f"ref_{label}",)).fetchone())
    assert bad_row["estimated"] == 1, f"expected estimated=1 for {label}"
    assert bad_row["tokens_in"] > 0 and bad_row["tokens_out"] > 0 and bad_row["micros"] > 0
    assert aicost.spent(con) >= before_spent, f"spent decreased for {label}"

# Direct aicost.record calls with invalid usage also fall back cleanly
for bad_pair in ((-50000000, 10), (True, False), (1.5, 2), (10, 1.5)):
    before_spent = aicost.spent(con)
    aicost.record(con, "probe", "ref_direct_bad", "deepseek-v4-flash", "req", "resp", 5, True, bad_pair)
    assert aicost.spent(con) >= before_spent
direct_rows = db.rows(con.execute("SELECT * FROM ai_calls WHERE ref='ref_direct_bad'").fetchall())
assert len(direct_rows) == 4 and all(r["estimated"] == 1 and r["micros"] > 0 for r in direct_rows)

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
            try:
                interview._ask(con, "fail_test", f"ref_{label}", "deepseek-v4-flash", "sys", [{"role": "user", "content": "hi"}], 64)
                raise AssertionError("expected interview.Unavailable")
            except interview.Unavailable as exc:
                tb = traceback.format_exc()
                assert TEST_SECRET not in str(exc), f"secret leaked in exception for {label}"
                assert TEST_SECRET not in tb, f"secret leaked in traceback for {label}"
                assert "Authorization" not in str(exc) and "Bearer" not in str(exc)
                assert "Authorization" not in tb and "Bearer" not in tb
    finally:
        httpx.post = orig_post

# Real httpx.post with an API key containing a newline (LocalProtocolError) must NOT leak the key into traceback
newline_key = "sk-secret\nline2"
with env(**(valid_compat | {"PB_AI_API_KEY": newline_key})):
    for call_fn in (
        lambda: interview._call("deepseek-v4-flash", "sys", [{"role": "user", "content": "hi"}], 64),
        lambda: interview._ask(con, "fail_test", "ref_newline", "deepseek-v4-flash", "sys", [{"role": "user", "content": "hi"}], 64),
    ):
        try:
            call_fn()
            raise AssertionError("expected interview.Unavailable")
        except interview.Unavailable as exc:
            tb = traceback.format_exc()
            assert "sk-secret" not in str(exc) and "line2" not in str(exc)
            assert "sk-secret" not in tb and "line2" not in tb, f"newline key leaked in traceback:\n{tb}"
            assert "Bearer" not in tb

all_rows = db.rows(con.execute("SELECT * FROM ai_calls").fetchall())
assert len(all_rows) == len(failure_cases) + 1
for r in all_rows:
    assert r["ok"] == 0
    assert TEST_SECRET not in r["request"] and TEST_SECRET not in r["response"]
    assert "sk-secret" not in r["request"] and "sk-secret" not in r["response"]
    assert "Authorization" not in r["request"] and "Authorization" not in r["response"]

# ---------------------------------------------------------------------------
# 7. interview.missing_config() & whatsapp.py missing-setting message
# ---------------------------------------------------------------------------
with env():
    assert interview.missing_config() == ["ANTHROPIC_API_KEY"]
with env(ANTHROPIC_API_KEY="sk-ant-test"):
    assert interview.missing_config() == []
with env(PB_AI_PROVIDER="openai_compat"):
    assert interview.missing_config() == [
        "PB_AI_BASE_URL",
        "PB_AI_API_KEY",
        "PB_TALK_MODEL",
        "PB_AI_PRIVACY_NOTICE_UPDATED",
    ]
with env(**(valid_compat | {"PB_TALK_MODEL": ""})):
    assert interview.missing_config() == ["PB_TALK_MODEL"]
with env(**valid_compat):
    assert interview.missing_config() == []
with env(PB_AI_PROVIDER="bedrock"):
    assert interview.missing_config() == ["PB_AI_PROVIDER"]

core.create_node(whatsapp.con, "goa-test", "Goa Test Commons", kind="pool")
core.create_node(whatsapp.con, "goa-test/shop", "Test Shop", kind="group", parent_id="goa-test")
tre = core.upsert_member(whatsapp.con, verified_by="coordinator", telegram_id=77, display="treasurer")
core.join_node(whatsapp.con, "goa-test", tre["id"], role="treasurer", auto_active=True)
wa_replies = []
orig_sender = whatsapp.sender
whatsapp.sender = types.SimpleNamespace(text=lambda to, body: wa_replies.append(body))
try:
    with env():
        whatsapp.try_out("919000000777", tre, "talk")
        assert "ANTHROPIC_API_KEY" in wa_replies[-1]
    with env(PB_AI_PROVIDER="openai_compat", PB_AI_BASE_URL="https://api.deepseek.com", PB_TALK_MODEL="deepseek-v4-flash"):
        whatsapp.try_out("919000000777", tre, "talk")
        msg = wa_replies[-1]
        assert "PB_AI_API_KEY" in msg and "PB_AI_PRIVACY_NOTICE_UPDATED" in msg
        assert "ANTHROPIC_API_KEY" not in msg and "PB_AI_BASE_URL" not in msg and "PB_TALK_MODEL" not in msg
    with env(PB_AI_PROVIDER="bedrock"):
        whatsapp.try_out("919000000777", tre, "talk")
        assert "PB_AI_PROVIDER" in wa_replies[-1] and "ANTHROPIC_API_KEY" not in wa_replies[-1]
finally:
    whatsapp.sender = orig_sender

# Also verify PB_AI_PRICES override works cleanly when loaded from env
override_json = json.dumps({"custom-ds": [0.15, 0.30]})
with env(PB_AI_PRICES=override_json):
    import importlib
    orig_prices = dict(aicost.PRICES)
    try:
        importlib.reload(aicost)
        assert aicost.price("custom-ds-v1") == (0.15, 0.30)
        assert aicost.price("deepseek-flash") == (0.30, 1.20)
        assert aicost.price("deepseek-v4-pro") == (1.32, 3.96)
    finally:
        aicost.PRICES = orig_prices

print("ok: test_ai_provider")
