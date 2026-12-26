"""
End-to-end TestClient suite for the Goa Business Commons Coordinator Console (`/c/<pool>`).

Runs against SQLite by default, and also against real Postgres 16 when `DATABASE_URL` is set.
Covers:
1. 401 (unauthenticated) + 403 (non-coordinator / unverified shop / cross-pool IDOR) on every new GET/POST route.
2. Broadcast preview (0 sends + hash), confirm (wrong hash refused, unsupported templates `commons_paid`/`commons_code`
   refused, exact-once send to verified shops only), resolve (`sent` and `retry` -> fresh preview -> confirm).
3. Drafts synthesize, update (clears lead consent on edit + XSS payload escaping), approve (`lead_reconsent_required`,
   `lead_not_consented`, `text_too_long`, and promotion to `proposals` after `record_lead_consent`).
4. Vote open-ticks -> tick ballots -> compute Equal Shares -> rupee receipts (`tick_ballot.format_rupee_receipt`) +
   shop-approval count + idempotent `advance` double-click no-op + 100-point `plans` -> `winner` round.
5. Shops parity (`verify`, `approve-member`, `applications.csv`, `work.json`, `/twin`) + child shop charter card.
"""
import os
import re
import sys
import tempfile
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("PB_DB", os.path.join(tempfile.mkdtemp(), "admin_console.sqlite"))
os.environ.setdefault("PB_BOT_USERNAME", "PublicBankBot")

from fastapi.testclient import TestClient  # noqa: E402
from publicbank import agent_drafting, broadcast, core, db, tick_ballot, web, whatsapp  # noqa: E402


class _FakeSender:
    def __init__(self, fail_phones: set[str] | None = None):
        self.sent: list[tuple[str, str, list]] = []
        self.fail_phones = fail_phones or set()

    def template_full(self, to: str, name: str, components: list[dict]):
        if to in self.fail_phones:
            raise RuntimeError("simulated network timeout 504")
        self.sent.append((to, name, components))
        return True


def _client(mid: str | None = None) -> TestClient:
    c = TestClient(web.app, base_url="http://pb.test", follow_redirects=False)
    if mid:
        c.cookies.set("pb", web.signer.dumps({"m": mid}))
    return c


def _seed_interview_summary(con, pool_id: str, biz_node_id: str, owner_id: str, summary_text: str) -> dict:
    iv_id = db.new_id("iv_")
    ts = db.now()
    with db.tx(con):
        con.execute(
            "INSERT INTO interviews (id,pool_id,node_id,member_id,status,rehearsal,confirmed,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (iv_id, pool_id, biz_node_id, owner_id, "confirmed", 0, "{}", ts, ts),
        )
    s = agent_drafting.propose_public_summary(
        con,
        iv_id,
        ask_fn=lambda _p: {"public_summary": summary_text, "consent_question": "unused"},
    )
    return agent_drafting.confirm_public_summary(con, s["id"], owner_id)


def run_admin_console_suite(con, prefix: str = "ac") -> None:
    orig_web_con = web.con
    orig_wa_con = whatsapp.con
    orig_sender = whatsapp.sender
    orig_tok = whatsapp.TOKEN
    web.con = con
    whatsapp.con = con
    whatsapp.TOKEN = "test-wa-token"
    fake = _FakeSender()
    whatsapp.sender = fake

    try:
        tag = f"{prefix}-{uuid.uuid4().hex[:6]}"
        pool_id = f"{tag}-goa"
        other_pool_id = f"{tag}-other"

        core.create_node(con, pool_id, "Goa Business Commons", kind="pool", pool_vote="nodes", pool_ratify="majority")
        core.create_node(con, other_pool_id, "Other Pool", kind="pool", pool_vote="nodes")

        coord = core.upsert_member(con, verified_by="coordinator", telegram_id=abs(hash(tag)) % 1000000 + 1, display="Pool Lead")
        core.join_node(con, pool_id, coord["id"], role="coordinator", auto_active=True)

        other_coord = core.upsert_member(con, verified_by="coordinator", telegram_id=abs(hash(tag)) % 1000000 + 2, display="Other Lead")
        core.join_node(con, other_pool_id, other_coord["id"], role="coordinator", auto_active=True)

        outsider = core.upsert_member(con, verified_by="web", wa_phone=f"919000{abs(hash(tag)) % 100000:05d}9", display="Outsider")

        rnd = core.open_round(con, pool_id, 500_000 * 100)
        other_rnd = core.open_round(con, other_pool_id, 100_000 * 100)

        # Register 3 shops: 2 verified, 1 unverified ('joined')
        base_num = 919800000000 + (abs(hash(tag)) % 900000) * 10
        a1 = core.apply(con, pool_id, business="Mapusa Spice Mill", applicant="Asha", role="owner", phone=str(base_num + 1), need="Shared cold storage", about="Spice mill", address="Market Rd, Mapusa")
        o1 = core.enter_from_application(con, a1["id"])
        core.verify_application(con, a1["id"], coord["id"])

        a2 = core.apply(con, pool_id, business="Coastal Bakery", applicant="Nikhil", role="owner", phone=str(base_num + 2), need="Shared cold storage", about="Bakery", address="Main Rd, Calangute")
        o2 = core.enter_from_application(con, a2["id"])
        core.verify_application(con, a2["id"], coord["id"])

        a3 = core.apply(con, pool_id, business="Unverified Pottery", applicant="Meera", role="owner", phone=str(base_num + 3), need="Kiln", about="Pottery", address="Siolim")
        o3 = core.enter_from_application(con, a3["id"])

        # Pending member on pool for Shops tab approval parity
        pend_mem = core.upsert_member(con, verified_by="web", wa_phone=str(base_num + 8), display="Pending Helper")
        core.join_node(con, pool_id, pend_mem["id"], role="member", auto_active=False)

        C = _client(coord["id"])
        O_VERIFIED = _client(o1["id"])
        O_UNVERIFIED = _client(o3["id"])
        O_OUTSIDER = _client(outsider["id"])
        C_OTHER = _client(other_coord["id"])
        ANON = _client()

        # ------------------------------------------------------------------
        # 1. Auth & 403 refusal on every new GET / POST route
        # ------------------------------------------------------------------
        get_routes = [
            f"/c/{pool_id}",
            f"/c/{pool_id}?tab=broadcast",
            f"/c/{pool_id}?tab=drafts",
            f"/c/{pool_id}?tab=vote",
            f"/c/{pool_id}?tab=shops",
        ]
        for path in get_routes:
            assert ANON.get(path).status_code == 401, path
            for bad_c in (O_VERIFIED, O_UNVERIFIED, O_OUTSIDER, C_OTHER):
                assert bad_c.get(path).status_code == 403, (path, bad_c)

        post_routes = [
            (f"/c/{pool_id}/broadcast/preview", {"campaign": "c1", "template": "commons_welcome"}),
            (f"/c/{pool_id}/broadcast/confirm", {"campaign": "c1", "template": "commons_welcome", "approval_hash": "x"}),
            (f"/c/{pool_id}/broadcast/resolve", {"campaign": "c1", "node_id": a1["node_id"], "outcome": "sent"}),
            (f"/c/{pool_id}/drafts/synthesize", {}),
            (f"/c/{pool_id}/drafts/update", {"draft_id": "id_none", "title": "t", "text": "x", "cost_rupees": "1000", "usage_rule": "u"}),
            (f"/c/{pool_id}/drafts/approve", {"draft_id": "id_none"}),
            (f"/c/{pool_id}/vote/open-ticks", {}),
        ]
        for path, data in post_routes:
            assert ANON.post(path, data=data).status_code == 401, path
            for bad_c in (O_VERIFIED, O_UNVERIFIED, O_OUTSIDER, C_OTHER):
                assert bad_c.post(path, data=data).status_code == 403, (path, bad_c)

        # Child shop page preserves charter/rules card for its coordinator
        r_child = O_VERIFIED.get(f"/c/{a1['node_id']}")
        assert r_child.status_code == 200 and "works like this" in r_child.text and "Agree and continue" in r_child.text

        # Theme & layout markers on root pool GET
        r_night = C.get(f"/c/{pool_id}?tab=broadcast&theme=night")
        assert r_night.status_code == 200 and 'data-theme="night"' in r_night.text
        assert "Unverified Pottery" not in r_night.text  # explicit ?tab=broadcast never leaks unverified shops
        assert "appearance: none" in r_night.text and "padding-right: 34px" in r_night.text

        # Finding #4 regression: Truly empty Drafts renders Sumi with aria-label only (no <span> caption),
        # while empty Drafts above populated summaries/needs omits Sumi.
        r_other_empty = C_OTHER.get(f"/c/{other_pool_id}?tab=drafts")
        assert r_other_empty.status_code == 200 and 'class="sumi-svg"' in r_other_empty.text
        assert 'aria-label="No AI drafts yet in this round"' in r_other_empty.text
        assert "<span>No AI drafts yet" not in r_other_empty.text

        # Finding #1 regression: Stored XSS & single-quote attribute escaping on /apply -> GET /c/<child_node_id>
        xss_biz = "D'Souza's </title><script>alert(1)</script>"
        r_app_xss = ANON.post(
            f"/apply/{other_pool_id}",
            data={
                "business": xss_biz,
                "applicant": "Rita",
                "role": "owner",
                "phone": str(base_num + 7)[-10:],
                "about": "Bakery",
                "challenge": ["equipment"],
                "team_size": "3",
                "need": "Shared oven",
                "share": ["equipment"],
                "address": "Lane 2",
                "place": "Mapusa",
                "consent": "1",
            },
        )
        assert r_app_xss.status_code in (200, 303)
        xss_app = [a for a in core.applications_of(con, other_pool_id) if "D'Souza's" in a["business"]][0]
        o_xss = core.enter_from_application(con, xss_app["id"])
        r_child_xss = _client(o_xss["id"]).get(f"/c/{xss_app['node_id']}")
        assert r_child_xss.status_code == 200
        assert "<script>alert(1)</script>" not in r_child_xss.text
        assert "&#x27;" in r_child_xss.text and "&lt;/title&gt;&lt;script&gt;alert(1)&lt;/script&gt;" in r_child_xss.text
        assert 'content="Coordinate' in r_child_xss.text

        # Finding #2 regression: empty step on /advance is a no-op, and pool treasurer can advance/twin a child shop
        r_empty_adv = C.post(f"/c/{pool_id}/advance", data={})
        assert r_empty_adv.status_code == 303 and "notice=stage_changed" in r_empty_adv.headers["location"]
        assert core.get_round(con, rnd["id"])["status"] == "proposals"
        pool_tre = core.upsert_member(con, verified_by="coordinator", telegram_id=abs(hash(tag)) % 1000000 + 3, display="Pool Treasurer")
        core.join_node(con, pool_id, pool_tre["id"], role="treasurer", auto_active=True)
        T_POOL = _client(pool_tre["id"])
        child_rnd = core.open_round(con, a1["node_id"], 20_000 * 100)
        core.add_proposal(con, child_rnd["id"], o1["id"], title="Child prop", text="Desc", ideal_paise=5_000 * 100, lead_id=o1["id"])
        assert T_POOL.post(f"/c/{a1['node_id']}/advance", data={"step": "freeze"}).status_code == 303
        assert core.get_round(con, child_rnd["id"])["status"] == "ballots"
        core.set_round_status(con, child_rnd["id"], "closed")
        core.open_round(con, a1["node_id"], 20_000 * 100)
        assert T_POOL.post(f"/c/{a1['node_id']}/twin").status_code == 303

        # ------------------------------------------------------------------
        # 2. Broadcast: preview, confirm (wrong hash, unsupported template, exact-once), resolve
        # ------------------------------------------------------------------
        # Unsupported templates refused strictly
        for bad_tpl in ("commons_paid", "commons_code", "commons_draft", "nope"):
            assert C.post(f"/c/{pool_id}/broadcast/preview", data={"campaign": "jan-1", "template": bad_tpl}).status_code == 400
            assert C.post(f"/c/{pool_id}/broadcast/confirm", data={"campaign": "jan-1", "template": bad_tpl, "approval_hash": "abc"}).status_code == 400
        assert len(fake.sent) == 0

        # Preview sends 0 messages and shows inline preview + hash
        r_prev = C.post(f"/c/{pool_id}/broadcast/preview", data={"campaign": "jan-1", "template": "commons_welcome"})
        assert r_prev.status_code == 303 and "preview=1" in r_prev.headers["location"]
        assert len(fake.sent) == 0

        r_prev_page = C.get(r_prev.headers["location"])
        assert r_prev_page.status_code == 200
        m_hash = re.search(r'name="approval_hash" value="([0-9a-f]{64})"', r_prev_page.text)
        assert m_hash, "approval_hash missing from broadcast preview"
        h_val = m_hash.group(1)
        assert "Goa Business Commons" in r_prev_page.text and "Confirm send" in r_prev_page.text
        assert "2 verified (2 to send)" in r_prev_page.text
        assert '<span class="mono">2 to send</span>' in r_prev_page.text
        assert "recipients" not in r_prev_page.text
        assert r_prev_page.text.count(h_val) == 1  # only inside hidden input, never displayed in preview UI

        # Wrong hash refused
        r_bad_h = C.post(
            f"/c/{pool_id}/broadcast/confirm",
            data={"campaign": "jan-1", "template": "commons_welcome", "approval_hash": "0" * 64},
        )
        assert r_bad_h.status_code == 400 and len(fake.sent) == 0

        # Right hash sends exact-once to verified shops only (2 sent, 0 to unverified)
        r_conf = C.post(
            f"/c/{pool_id}/broadcast/confirm",
            data={"campaign": "jan-1", "template": "commons_welcome", "approval_hash": h_val},
        )
        assert r_conf.status_code == 303
        loc_conf = r_conf.headers["location"]
        assert "notice=broadcast_sent" in loc_conf
        for forbidden_q in ("sent=", "failed=", "needs_check=", "skipped="):
            assert forbidden_q not in loc_conf
        r_conf_page = C.get(loc_conf)
        assert r_conf_page.status_code == 200 and "Broadcast finished: 2 sent, 0 failed, 0 needs check." in r_conf_page.text
        assert len(fake.sent) == 2
        assert {p for p, _, _ in fake.sent} == {str(base_num + 1), str(base_num + 2)}

        # Re-confirming same campaign sends 0 more (exact-once)
        r_conf2 = C.post(
            f"/c/{pool_id}/broadcast/confirm",
            data={"campaign": "jan-1", "template": "commons_welcome", "approval_hash": h_val},
        )
        assert r_conf2.status_code == 303 and "notice=broadcast_sent" in r_conf2.headers["location"]
        assert "sent=" not in r_conf2.headers["location"]
        assert len(fake.sent) == 2

        # "made-up counts in the link are not shown" — URL query params never spoof notice counts
        r_spoof = C.get(f"/c/{pool_id}?tab=broadcast&campaign=jan-1&notice=broadcast_sent&sent=500&failed=99&needs_check=77")
        assert r_spoof.status_code == 200
        spoof_notice = re.search(r'<div class="notice-strip"[^>]*>.*?</div>', r_spoof.text).group(0)
        assert "500" not in spoof_notice and "99" not in spoof_notice and "77" not in spoof_notice
        assert "500 sent" not in r_spoof.text and "99 failed" not in r_spoof.text and "77 needs check" not in r_spoof.text
        assert "Broadcast finished: 2 sent, 0 failed, 0 needs check." in r_spoof.text
        r_spoof_empty = C.get(f"/c/{pool_id}?tab=broadcast&campaign=never-sent&notice=broadcast_sent&sent=500&failed=99")
        assert r_spoof_empty.status_code == 200
        spoof_empty_notice = re.search(r'<div class="notice-strip"[^>]*>.*?</div>', r_spoof_empty.text).group(0)
        assert "500" not in spoof_empty_notice and "99" not in spoof_empty_notice
        assert "500 sent" not in r_spoof_empty.text and "99 failed" not in r_spoof_empty.text
        assert "Broadcast finished: 0 sent, 0 failed, 0 needs check." in r_spoof_empty.text

        # Simulate ambiguous 'unknown' (needs_check) on a2 in a second campaign, test resolve sent + retry
        fake.sent.clear()
        fake.fail_phones = {str(base_num + 2)}
        r_p2 = C.get(C.post(f"/c/{pool_id}/broadcast/preview", data={"campaign": "jan-2", "template": "commons_swap"}).headers["location"])
        h2 = re.search(r'name="approval_hash" value="([0-9a-f]{64})"', r_p2.text).group(1)
        r_c2 = C.post(f"/c/{pool_id}/broadcast/confirm", data={"campaign": "jan-2", "template": "commons_swap", "approval_hash": h2})
        assert r_c2.status_code == 303 and "notice=broadcast_sent" in r_c2.headers["location"]
        assert "sent=" not in r_c2.headers["location"] and "needs_check=" not in r_c2.headers["location"]
        r_c2_page = C.get(r_c2.headers["location"])
        assert "Broadcast finished: 1 sent, 0 failed, 1 needs check." in r_c2_page.text

        # Resolve as retry -> marks 'failed', failed row renders RETRY -> broadcast/preview (no "failed · use preview" prose)
        r_b2_warn = C.get(f"/c/{pool_id}?tab=broadcast&campaign=jan-2")
        assert "Mark sent" in r_b2_warn.text and "Retry" in r_b2_warn.text
        assert '<header class="stage-strip" aria-label="Pool summary"><div class="stage-strip__line"><span class="dot dot--warn"' in r_b2_warn.text
        r_res_retry = C.post(f"/c/{pool_id}/broadcast/resolve", data={"campaign": "jan-2", "node_id": a2["node_id"], "outcome": "retry"})
        assert r_res_retry.status_code == 303
        assert db.row(con.execute("SELECT status FROM broadcast_log WHERE campaign=? AND node_id=?", ("jan-2", a2["node_id"])).fetchone())["status"] == "failed"
        r_b2_err = C.get(f"/c/{pool_id}?tab=broadcast&campaign=jan-2")
        assert '<header class="stage-strip" aria-label="Pool summary"><div class="stage-strip__line"><span class="dot dot--err"' in r_b2_err.text
        assert "failed · use preview" not in r_b2_err.text
        assert f'<form method="post" action="/c/{pool_id}/broadcast/preview">' in r_b2_err.text
        assert 'class="btn-ghost">Retry</button>' in r_b2_err.text

        fake.fail_phones.clear()
        r_p2_retry = C.get(C.post(f"/c/{pool_id}/broadcast/preview", data={"campaign": "jan-2", "template": "commons_swap"}).headers["location"])
        h2_retry = re.search(r'name="approval_hash" value="([0-9a-f]{64})"', r_p2_retry.text).group(1)
        assert "2 verified (1 to send)" in r_p2_retry.text
        assert '<span class="mono">1 to send</span>' in r_p2_retry.text
        assert "recipients" not in r_p2_retry.text
        assert r_p2_retry.text.count(h2_retry) == 1
        assert f"Confirm send · {h2_retry[:6]}" in r_p2_retry.text
        r_c2_retry = C.post(f"/c/{pool_id}/broadcast/confirm", data={"campaign": "jan-2", "template": "commons_swap", "approval_hash": h2_retry})
        assert r_c2_retry.status_code == 303 and "notice=broadcast_sent" in r_c2_retry.headers["location"]
        assert "Broadcast finished: 2 sent, 0 failed, 0 needs check." in C.get(r_c2_retry.headers["location"]).text
        assert fake.sent[-1][0] == str(base_num + 2)

        # Resolve as sent on a third campaign 'unknown' row
        with db.tx(con):
            con.execute(
                "INSERT INTO broadcast_log (campaign,node_id,phone,template,status,approved_by,sent_at) VALUES (?,?,?,?,?,?,?)",
                ("jan-3", a1["node_id"], str(base_num + 1), "commons_link", "unknown", coord["id"], db.now()),
            )
        r_res_sent = C.post(f"/c/{pool_id}/broadcast/resolve", data={"campaign": "jan-3", "node_id": a1["node_id"], "outcome": "sent"})
        assert r_res_sent.status_code == 303
        assert db.row(con.execute("SELECT status FROM broadcast_log WHERE campaign=? AND node_id=?", ("jan-3", a1["node_id"])).fetchone())["status"] == "sent"

        # Non-verified shop rows present in broadcast_log (outside verified_recs) still count in sent/failed metrics
        with db.tx(con):
            con.execute(
                "INSERT INTO broadcast_log (campaign,node_id,phone,template,status,approved_by,sent_at) VALUES (?,?,?,?,?,?,?)",
                ("jan-unv-sent", a3["node_id"], str(base_num + 3), "commons_welcome", "sent", coord["id"], db.now()),
            )
            con.execute(
                "INSERT INTO broadcast_log (campaign,node_id,phone,template,status,approved_by,sent_at) VALUES (?,?,?,?,?,?,?)",
                ("jan-unv-fail", a3["node_id"], str(base_num + 3), "commons_welcome", "failed", coord["id"], db.now()),
            )
        r_unv_sent = C.get(f"/c/{pool_id}?tab=broadcast&campaign=jan-unv-sent").text
        assert '<span class="metric-pair"><span class="dot dot--ok" aria-label="Sent"></span><span>1</span></span>' in r_unv_sent
        assert '<span class="metric-pair"><span class="dot dot--err" aria-label="Failed"></span><span>0</span></span>' in r_unv_sent
        r_unv_fail = C.get(f"/c/{pool_id}?tab=broadcast&campaign=jan-unv-fail").text
        assert '<span class="metric-pair"><span class="dot dot--ok" aria-label="Sent"></span><span>0</span></span>' in r_unv_fail
        assert '<span class="metric-pair"><span class="dot dot--err" aria-label="Failed"></span><span>1</span></span>' in r_unv_fail

        # ------------------------------------------------------------------
        # 3. Drafts: synthesize, update (XSS + consent clear), approve (reconsent, text_too_long, promote)
        # ------------------------------------------------------------------
        _seed_interview_summary(con, pool_id, a1["node_id"], o1["id"], "Shared cold storage near Mapusa market")
        _seed_interview_summary(con, pool_id, a2["node_id"], o2["id"], "Shared cold storage for bakery and spices")

        # Finding #4: Empty Drafts sub-section above populated approved summaries must NOT render Sumi
        r_d_sub = C.get(f"/c/{pool_id}?tab=drafts")
        assert r_d_sub.status_code == 200 and 'class="sumi-svg"' not in r_d_sub.text and "No AI drafts yet in this round." in r_d_sub.text

        r_syn = C.post(f"/c/{pool_id}/drafts/synthesize")
        assert r_syn.status_code == 303 and "synthesized=1" in r_syn.headers["location"]
        drafts = agent_drafting.list_drafts(con, rnd["id"])
        assert len(drafts) == 1
        d1 = drafts[0]

        # Cross-pool IDOR check on draft update & approve
        assert C_OTHER.post(f"/c/{other_pool_id}/drafts/update", data={"draft_id": d1["id"], "title": "Hijack", "text": "x", "cost_rupees": "100", "usage_rule": "y"}).status_code == 403
        assert C_OTHER.post(f"/c/{other_pool_id}/drafts/approve", data={"draft_id": d1["id"]}).status_code == 403

        # XSS payload test in draft title/text/usage_rule
        xss = """'"><script>alert(1)</script>"""
        r_xss = C.post(
            f"/c/{pool_id}/drafts/update",
            data={
                "draft_id": d1["id"],
                "title": f"Cold room {xss}",
                "text": f"Shared room {xss}",
                "cost_rupees": "120000",
                "usage_rule": f"2 crates {xss}",
            },
        )
        assert r_xss.status_code == 303
        r_d_html = C.get(f"/c/{pool_id}?tab=drafts").text
        assert "<script>alert(1)</script>" not in r_d_html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in r_d_html
        assert "&#x27;&quot;&gt;&lt;script&gt;" in r_d_html

        # Clean update + lead consent + term-mismatch refusal (lead_reconsent_required)
        C.post(
            f"/c/{pool_id}/drafts/update",
            data={
                "draft_id": d1["id"],
                "title": "Shared cold storage",
                "text": "Solar cold room near Mapusa market.",
                "cost_rupees": "120000",
                "usage_rule": "2 crates per shop daily.",
            },
        )
        agent_drafting.record_lead_consent(con, d1["id"], o1["id"])
        assert agent_drafting.get_draft(con, d1["id"])["lead_consent_hash"]

        # Approve with altered terms before re-consent -> lead_reconsent_required (400)
        r_reconsent = C.post(
            f"/c/{pool_id}/drafts/approve",
            data={
                "draft_id": d1["id"],
                "title": "Shared cold storage",
                "text": "Solar cold room near Mapusa market.",
                "cost_rupees": "150000",
                "usage_rule": "2 crates per shop daily.",
            },
        )
        assert r_reconsent.status_code == 400 and "lead_reconsent_required" in r_reconsent.text

        # Update clears lead consent and disables Approve button
        C.post(
            f"/c/{pool_id}/drafts/update",
            data={
                "draft_id": d1["id"],
                "title": "Shared cold storage",
                "text": "Solar cold room near Mapusa market.",
                "cost_rupees": "150000",
                "usage_rule": "2 crates per shop daily.",
            },
        )
        d1_after = agent_drafting.get_draft(con, d1["id"])
        assert not d1_after["lead_consent_hash"] and d1_after["lead_consented_by"] is None
        assert "Approve to ballot</button>" in C.get(f"/c/{pool_id}?tab=drafts").text

        # Re-consent then approve -> promotes to proposals!
        agent_drafting.record_lead_consent(con, d1["id"], o1["id"])
        r_app_ok = C.post(f"/c/{pool_id}/drafts/approve", data={"draft_id": d1["id"]})
        assert r_app_ok.status_code == 303 and "approved_draft=1" in r_app_ok.headers["location"]
        d1_done = agent_drafting.get_draft(con, d1["id"])
        assert d1_done["status"] == "approved" and d1_done["proposal_id"]

        # text_too_long refused
        _seed_interview_summary(con, pool_id, a1["node_id"], o1["id"], "Bulk packaging pouches")
        # Create a 2nd draft directly for text_too_long check
        s_long = agent_drafting.list_summaries(con, pool_id, status="approved")[-1]
        long_id = db.new_id("id_")
        with db.tx(con):
            con.execute(
                """INSERT INTO idea_drafts (id,pool_id,round_id,title,norm_title,text,cost_paise,usage_rule,supporting_nodes,source_summary_ids,input_summary_ids,status,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (long_id, pool_id, rnd["id"], "Long text draft", "long text draft", "z" * 1995, 40000_00, "Only members", "[]", f'["{s_long["id"]}"]', f'["{s_long["id"]}"]', "pending_approval", db.now(), db.now()),
            )
        agent_drafting.record_lead_consent(con, long_id, o2["id"])
        r_long = C.post(f"/c/{pool_id}/drafts/approve", data={"draft_id": long_id})
        assert r_long.status_code == 400 and "text_too_long" in r_long.text

        # Seed a rejected draft as well and verify Drafts tab renders approved/rejected/pending states accurately
        rej_id = db.new_id("id_")
        with db.tx(con):
            con.execute(
                """INSERT INTO idea_drafts (id,pool_id,round_id,title,norm_title,text,cost_paise,usage_rule,supporting_nodes,source_summary_ids,input_summary_ids,status,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (rej_id, pool_id, rnd["id"], "Rejected awning", "rejected awning", "Awning text", 10000_00, "Open", "[]", f'["{s_long["id"]}"]', f'["{s_long["id"]}"]', "pending_approval", db.now(), db.now()),
            )
        agent_drafting.reject_draft(con, rej_id, coord["id"])
        r_drafts_mixed = C.get(f"/c/{pool_id}?tab=drafts").text
        assert '<span>2/3</span>' in r_drafts_mixed  # d1 approved + long_id has matching lead consent; rej_id is rejected
        assert 'title="Approved to ballot"' in r_drafts_mixed
        assert 'title="Leader agreed"' in r_drafts_mixed
        assert 'title="Rejected"' in r_drafts_mixed
        assert '<span class="mono">approved</span>' in r_drafts_mixed
        assert '<span class="mono">rejected</span>' in r_drafts_mixed
        assert r_drafts_mixed.count("Approve to ballot</button>") == 1  # only pending_approval long_id keeps button
        assert r_drafts_mixed.count("Save draft</button>") == 1

        # Second eligible proposal so Equal Shares chooses cleanly
        p2 = core.add_proposal(con, rnd["id"], o2["id"], title="Bulk packaging pouches", text="Kraft pouches.", ideal_paise=60_000 * 100, lead_id=o2["id"])
        assert p2["status"] == "eligible"

        # ------------------------------------------------------------------
        # 4. Vote: open-ticks -> ballots -> compute (idempotent!) -> rupee receipts -> close
        # ------------------------------------------------------------------
        # Vote tab proposals stage for ticks
        r_v0 = C.get(f"/c/{pool_id}?tab=vote")
        assert r_v0.status_code == 200 and "Open tick vote</button>" in r_v0.text

        r_open_t = C.post(f"/c/{pool_id}/vote/open-ticks")
        assert r_open_t.status_code == 303
        rnd_b = core.get_round(con, rnd["id"])
        assert rnd_b["status"] == "ballots" and rnd_b["ballot_kind"] == "ticks"

        props = core.eligible_proposals(con, rnd["id"])
        tick_ballot.submit_tick_ballot(con, rnd["id"], o1["id"], [props[0]["id"], props[1]["id"]])
        tick_ballot.submit_tick_ballot(con, rnd["id"], o2["id"], [props[0]["id"]])

        r_v1 = C.get(f"/c/{pool_id}?tab=vote")
        assert r_v1.status_code == 200 and "2/2 voted" in r_v1.text and "Close &amp; count Equal Shares" in r_v1.text
        panel_v1 = r_v1.text[r_v1.text.index('<section id="panel-vote"'):]
        assert "<span>2/2 voted</span>" in panel_v1
        assert '<div class="row__muted-num">2/2</div>' in panel_v1
        assert '<div class="row__muted-num">1/2</div>' in panel_v1

        # First compute advances ballots -> ratifying
        r_comp = C.post(f"/c/{pool_id}/advance", data={"step": "compute", "tab": "vote"})
        assert r_comp.status_code == 303
        assert core.get_round(con, rnd["id"])["status"] == "ratifying"

        # Double-click compute is a clean NO-OP (never closes ratifying early!)
        r_comp2 = C.post(f"/c/{pool_id}/advance", data={"step": "compute", "tab": "vote"})
        assert r_comp2.status_code == 303 and "notice=stage_changed" in r_comp2.headers["location"]
        assert core.get_round(con, rnd["id"])["status"] == "ratifying"

        # Vote tab shows coordinator rupee receipts + single shop-approval count + disabled Approve & payout + Close, not approved until threshold met
        r_v2 = C.get(f"/c/{pool_id}?tab=vote")
        assert r_v2.status_code == 200
        assert "Your share went to:" not in r_v2.text
        assert "Shared cold storage (₹" in r_v2.text
        assert r_v2.text.count("0/2 shops approved") == 1
        assert 'disabled aria-disabled="true">Approve &amp; payout</button>' in r_v2.text
        assert '<input type="hidden" name="expected_verdict" value="ratified">' in r_v2.text
        assert '<summary class="btn-danger">Close, not approved</summary>' in r_v2.text
        assert '<input type="hidden" name="expected_verdict" value="failed">' in r_v2.text
        assert '<button type="submit" class="btn-danger">Confirm close</button>' in r_v2.text

        # Ratify + close (all stages of Vote tab for ballot_kind='ticks' including ratified)
        plan_id = core.get_round(con, rnd["id"])["winner_plan_id"]
        core.submit_ratification(con, rnd["id"], o1["id"], plan_id, "approve")
        core.submit_ratification(con, rnd["id"], o2["id"], plan_id, "approve")
        r_v2_ok = C.get(f"/c/{pool_id}?tab=vote")
        assert r_v2_ok.text.count("2/2 shops approved") == 1
        assert 'disabled aria-disabled="true">Approve &amp; payout</button>' not in r_v2_ok.text
        assert 'class="btn-primary">Approve &amp; payout</button>' in r_v2_ok.text
        assert "Close, not approved" not in r_v2_ok.text
        assert C.post(f"/c/{pool_id}/advance", data={"step": "close", "tab": "vote", "expected_verdict": "ratified"}).status_code == 303
        assert core.get_round(con, rnd["id"])["status"] == "ratified"
        r_v3_ratified = C.get(f"/c/{pool_id}?tab=vote")
        assert r_v3_ratified.status_code == 200 and '<span class="mono">ratified</span>' in r_v3_ratified.text
        panel_v3 = r_v3_ratified.text[r_v3_ratified.text.index('<section id="panel-vote"'):]
        assert 'title="Funded"' in panel_v3

        # "round every shop refused can be closed on the page and pays nothing" + race guards (ballot_kind='ticks')
        core.set_round_status(con, rnd["id"], "closed")
        rnd_refuse = core.open_round(con, pool_id, 200_000 * 100)
        p_ref = core.add_proposal(con, rnd_refuse["id"], o1["id"], title="Refused canopy", text="Canopy", ideal_paise=40_000 * 100, lead_id=o1["id"])
        assert C.post(f"/c/{pool_id}/vote/open-ticks").status_code == 303
        tick_ballot.submit_tick_ballot(con, rnd_refuse["id"], o1["id"], [p_ref["id"]])
        tick_ballot.submit_tick_ballot(con, rnd_refuse["id"], o2["id"], [p_ref["id"]])
        assert C.post(f"/c/{pool_id}/advance", data={"step": "compute", "tab": "vote"}).status_code == 303
        ref_plan_id = core.get_round(con, rnd_refuse["id"])["winner_plan_id"]
        core.submit_ratification(con, rnd_refuse["id"], o1["id"], ref_plan_id, "reject")
        core.submit_ratification(con, rnd_refuse["id"], o2["id"], ref_plan_id, "reject")

        r_ref = C.get(f"/c/{pool_id}?tab=vote")
        assert r_ref.status_code == 200
        assert "0/2 shops approved" in r_ref.text
        assert 'disabled aria-disabled="true">Approve &amp; payout</button>' in r_ref.text
        assert '<summary class="btn-danger">Close, not approved</summary>' in r_ref.text
        assert '<input type="hidden" name="step" value="close">' in r_ref.text
        assert '<input type="hidden" name="expected_verdict" value="failed">' in r_ref.text
        assert '<button type="submit" class="btn-danger">Confirm close</button>' in r_ref.text

        # Invalid expected_verdict rejected cleanly
        assert C.post(f"/c/{pool_id}/advance", data={"step": "close", "tab": "vote", "expected_verdict": "bogus"}).status_code == 400

        # "late approval: Close, not approved never pays"
        core.submit_ratification(con, rnd_refuse["id"], o1["id"], ref_plan_id, "approve")
        core.submit_ratification(con, rnd_refuse["id"], o2["id"], ref_plan_id, "approve")
        r_late_app = C.post(f"/c/{pool_id}/advance", data={"step": "close", "tab": "vote", "expected_verdict": "failed"})
        assert r_late_app.status_code == 303 and "notice=stage_changed" in r_late_app.headers["location"]
        assert core.get_round(con, rnd_refuse["id"])["status"] == "ratifying"
        assert db.row(con.execute("SELECT COUNT(*) AS c FROM payouts WHERE round_id=?", (rnd_refuse["id"],)).fetchone())["c"] == 0
        assert db.row(con.execute("SELECT COUNT(*) AS c FROM decisions WHERE round_id=?", (rnd_refuse["id"],)).fetchone())["c"] == 0

        # "withdrawn approval: Approve & payout never closes the round as failed"
        with db.tx(con):
            con.execute("DELETE FROM ratifications WHERE round_id=?", (rnd_refuse["id"],))
        r_withdrawn = C.post(f"/c/{pool_id}/advance", data={"step": "close", "tab": "vote", "expected_verdict": "ratified"})
        assert r_withdrawn.status_code == 303 and "notice=stage_changed" in r_withdrawn.headers["location"]
        assert core.get_round(con, rnd_refuse["id"])["status"] == "ratifying"
        assert db.row(con.execute("SELECT COUNT(*) AS c FROM payouts WHERE round_id=?", (rnd_refuse["id"],)).fetchone())["c"] == 0
        assert db.row(con.execute("SELECT COUNT(*) AS c FROM decisions WHERE round_id=?", (rnd_refuse["id"],)).fetchone())["c"] == 0

        # Direct core.close_ratification guard raises PBError("verdict_changed") inside tx without modifying DB
        try:
            core.close_ratification(con, rnd_refuse["id"], ref_plan_id, expected_verdict="ratified")
            assert False, "expected verdict_changed"
        except core.PBError as e:
            assert e.code == "verdict_changed"
        assert core.get_round(con, rnd_refuse["id"])["status"] == "ratifying"

        # Now confirm close as failed with matching expected_verdict="failed"
        core.submit_ratification(con, rnd_refuse["id"], o1["id"], ref_plan_id, "reject")
        core.submit_ratification(con, rnd_refuse["id"], o2["id"], ref_plan_id, "reject")
        r_close_ref = C.post(f"/c/{pool_id}/advance", data={"step": "close", "tab": "vote", "expected_verdict": "failed"})
        assert r_close_ref.status_code == 303
        assert core.get_round(con, rnd_refuse["id"])["status"] == "failed"
        assert len(core.payout_queue(con, rnd_refuse["id"])) == 0
        assert db.row(con.execute("SELECT COUNT(*) AS c FROM payouts WHERE round_id=?", (rnd_refuse["id"],)).fetchone())["c"] == 0
        r_ref_closed = C.get(f"/c/{pool_id}?tab=vote")
        assert r_ref_closed.status_code == 200
        assert '<span class="mono">not approved</span>' in r_ref_closed.text
        assert '<span class="mono">failed</span>' not in r_ref_closed.text
        assert "winners" not in r_ref_closed.text.lower()
        assert "-₹" not in r_ref_closed.text
        panel_ref_closed = r_ref_closed.text[r_ref_closed.text.index('<section id="panel-vote"'):]
        assert 'title="Not approved"' in panel_ref_closed and 'title="Funded"' not in panel_ref_closed

        # Also verify ALL Vote tab stages for ballot_kind='points' (proposals -> ballots -> plans -> ratifying refused/approved -> failed/ratified)
        oa = core.apply(con, other_pool_id, business="Other Shop", applicant="Dev", role="owner", phone=str(base_num + 9), need="Sign", about="Shop", address="Mapusa")
        oo = core.enter_from_application(con, oa["id"])
        core.verify_application(con, oa["id"], other_coord["id"])
        op = core.add_proposal(con, other_rnd["id"], oo["id"], title="Shop sign", text="Sign", ideal_paise=10_000 * 100, lead_id=oo["id"])
        op_zero = core.add_proposal(con, other_rnd["id"], oo["id"], title="Zero pts idea", text="Zero", ideal_paise=5_000 * 100, lead_id=oo["id"])
        assert "Open tick vote</button>" in C_OTHER.get(f"/c/{other_pool_id}?tab=vote").text
        assert C_OTHER.post(f"/c/{other_pool_id}/advance", data={"step": "freeze", "tab": "vote"}).status_code == 303
        r_pts_ballots = C_OTHER.get(f"/c/{other_pool_id}?tab=vote")
        assert r_pts_ballots.status_code == 200 and "Close ballots → compute plans" in r_pts_ballots.text
        core.submit_ballot(con, other_rnd["id"], oo["id"], {op["id"]: 100, op_zero["id"]: 0})
        r_pts_after_b = C_OTHER.get(f"/c/{other_pool_id}?tab=vote").text
        assert "1/1 voted" in r_pts_after_b
        panel_pts_b = r_pts_after_b[r_pts_after_b.index('<section id="panel-vote"'):]
        assert '<div class="row__muted-num">1/1</div>' in panel_pts_b and '<div class="row__muted-num">0/1</div>' in panel_pts_b
        assert C_OTHER.post(f"/c/{other_pool_id}/advance", data={"step": "compute", "tab": "vote"}).status_code == 303
        assert core.get_round(con, other_rnd["id"])["status"] == "plans"
        assert "Close ranking" in C_OTHER.get(f"/c/{other_pool_id}?tab=vote").text
        assert C_OTHER.post(f"/c/{other_pool_id}/advance", data={"step": "winner", "tab": "vote"}).status_code == 303
        assert core.get_round(con, other_rnd["id"])["status"] == "ratifying"
        other_plan_id = core.get_round(con, other_rnd["id"])["winner_plan_id"]
        core.submit_ratification(con, other_rnd["id"], oo["id"], other_plan_id, "reject")
        r_pts_ref = C_OTHER.get(f"/c/{other_pool_id}?tab=vote")
        assert 'disabled aria-disabled="true">Approve &amp; payout</button>' in r_pts_ref.text
        assert '<summary class="btn-danger">Close, not approved</summary>' in r_pts_ref.text
        assert C_OTHER.post(f"/c/{other_pool_id}/advance", data={"step": "close", "tab": "vote", "expected_verdict": "failed"}).status_code == 303
        assert core.get_round(con, other_rnd["id"])["status"] == "failed"
        assert db.row(con.execute("SELECT COUNT(*) AS c FROM payouts WHERE round_id=?", (other_rnd["id"],)).fetchone())["c"] == 0
        r_pts_closed = C_OTHER.get(f"/c/{other_pool_id}?tab=vote")
        assert '<span class="mono">not approved</span>' in r_pts_closed.text
        assert '<span class="mono">failed</span>' not in r_pts_closed.text
        assert "winners" not in r_pts_closed.text.lower()
        assert "-₹" not in r_pts_closed.text

        # And points round approved -> ratified
        core.set_round_status(con, other_rnd["id"], "closed")
        other_rnd_ok = core.open_round(con, other_pool_id, 100_000 * 100)
        op2 = core.add_proposal(con, other_rnd_ok["id"], oo["id"], title="Shop sign 2", text="Sign", ideal_paise=10_000 * 100, lead_id=oo["id"])
        assert C_OTHER.post(f"/c/{other_pool_id}/advance", data={"step": "freeze", "tab": "vote"}).status_code == 303
        core.submit_ballot(con, other_rnd_ok["id"], oo["id"], {op2["id"]: 100})
        assert C_OTHER.post(f"/c/{other_pool_id}/advance", data={"step": "compute", "tab": "vote"}).status_code == 303
        assert C_OTHER.post(f"/c/{other_pool_id}/advance", data={"step": "winner", "tab": "vote"}).status_code == 303
        other_plan_ok = core.get_round(con, other_rnd_ok["id"])["winner_plan_id"]
        core.submit_ratification(con, other_rnd_ok["id"], oo["id"], other_plan_ok, "approve")
        r_pts_ok = C_OTHER.get(f"/c/{other_pool_id}?tab=vote")
        assert 'class="btn-primary">Approve &amp; payout</button>' in r_pts_ok.text
        assert "Close, not approved" not in r_pts_ok.text
        assert C_OTHER.post(f"/c/{other_pool_id}/advance", data={"step": "close", "tab": "vote"}).status_code == 303
        assert core.get_round(con, other_rnd_ok["id"])["status"] == "ratified"
        assert db.row(con.execute("SELECT COUNT(*) AS c FROM payouts WHERE round_id=?", (other_rnd_ok["id"],)).fetchone())["c"] == 1
        assert '<span class="mono">ratified</span>' in C_OTHER.get(f"/c/{other_pool_id}?tab=vote").text

        # ------------------------------------------------------------------
        # 5. Shops parity (verify, approve-member, CSV, work.json, /twin)
        # ------------------------------------------------------------------
        a4_new = core.apply(con, pool_id, business="Registered Only Tailors", applicant="Sita", role="owner", phone=str(base_num + 4), need="Sewing", about="Tailor", address="Colva")
        assert a4_new["status"] == "new"
        r_shops = C.get(f"/c/{pool_id}?tab=shops")
        assert r_shops.status_code == 200 and "Unverified Pottery" in r_shops.text and "Pending Helper" in r_shops.text
        assert 'title="verified"' in r_shops.text and 'title="joined"' in r_shops.text and 'title="registered"' in r_shops.text
        assert r_shops.text.count("Verify</button>") == 1 and "Send card</a>" in r_shops.text
        shop_rows = r_shops.text.split('<div class="row row--shop"')
        pottery_row = next(r for r in shop_rows if "Unverified Pottery" in r)
        tailors_row = next(r for r in shop_rows if "Registered Only Tailors" in r)
        assert 'title="joined"' in pottery_row and "Verify</button>" in pottery_row
        assert 'title="registered"' in tailors_row and "Send card</a>" in tailors_row
        assert C.post(f"/c/{pool_id}/approve-member", data={"member_id": pend_mem["id"], "tab": "shops"}).status_code == 303
        assert core.is_role(con, pool_id, pend_mem["id"], ("member",))
        assert C.post(f"/c/{pool_id}/verify", data={"application_id": a3["id"], "tab": "shops"}).status_code == 303
        assert not core.is_unverified_child(con, a3["node_id"])

        r_csv = C.get(f"/c/{pool_id}/applications.csv")
        assert r_csv.status_code == 200 and "Mapusa Spice Mill" in r_csv.text
        r_wk = C.get(f"/c/{pool_id}/work.json")
        assert r_wk.status_code == 200 and "work_businesses" in r_wk.json()

        # Drafts tab keeps "Draft proposals from needs" -> /twin
        assert "Draft proposals from needs" in C.get(f"/c/{pool_id}?tab=drafts").text
        core.set_round_status(con, other_rnd_ok["id"], "closed")
        core.open_round(con, other_pool_id, 100_000 * 100)
        r_twin = C_OTHER.post(f"/c/{other_pool_id}/twin", data={"tab": "drafts"})
        assert r_twin.status_code == 303 and "tab=drafts" in r_twin.headers["location"]
    finally:
        web.con = orig_web_con
        whatsapp.con = orig_wa_con
        whatsapp.sender = orig_sender
        whatsapp.TOKEN = orig_tok


if __name__ == "__main__":
    sq = db.connect(os.path.join(tempfile.mkdtemp(), "ac.sqlite"))
    try:
        run_admin_console_suite(sq, prefix="sq")
    finally:
        sq.close()
    print("SQLITE ADMIN CONSOLE OK · 403 guards · broadcast preview/confirm/resolve · drafts XSS/consent/approve · vote ticks/idempotent/100pt · shops parity")

    pg_url = os.environ.get("DATABASE_URL")
    if pg_url:
        pg = db.connect(pg_url)
        try:
            run_admin_console_suite(pg, prefix="pg")
        finally:
            pg.close()
        print("PG ADMIN CONSOLE OK · real Postgres 16 E2E passed")
    else:
        print("PG ADMIN CONSOLE SKIPPED · DATABASE_URL unset")
