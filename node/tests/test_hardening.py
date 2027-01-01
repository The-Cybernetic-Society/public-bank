"""The public web surface, as someone who means harm would use it: another pool's treasurer at the payout queue, a cross-site
POST riding a signed-in browser, the API listing, framing, and the session cookie."""
import os
import sys
import tempfile

os.environ["PB_DB"] = os.path.join(tempfile.mkdtemp(), "t.sqlite")
os.environ.update({"PB_SECRET": "test", "PB_TWIN_INLINE": "1", "PB_TWIN_WARM": "0", "PB_BASE_URL": "https://commons.example"})
for k in ("TELEGRAM_BOT_TOKEN", "ANTHROPIC_API_KEY", "PB_WA_TOKEN", "DATABASE_URL", "PB_OLD_HOSTS", "PB_APP_ORIGINS"):
    os.environ.pop(k, None)
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from publicbank import core, db, web  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

con = web.con


def client(mid=None):
    c = TestClient(web.app, base_url="https://commons.example")
    if mid:
        c.cookies.set("pb", web.signer.dumps({"m": mid}))
    return c


# --- two pools, each with its own treasurer and one payout waiting --------------------------------------------------
tre, pay = {}, {}
for pool in ("pool-p", "pool-q"):
    core.create_node(con, pool, pool.upper(), kind="pool")
    t = core.upsert_member(con, verified_by="coordinator", telegram_id=100 + len(tre), display=f"treasurer {pool}")
    core.join_node(con, pool, t["id"], role="treasurer", auto_active=True)
    lead = core.upsert_member(con, verified_by="coordinator", telegram_id=200 + len(tre), display=f"lead {pool}")
    core.join_node(con, pool, lead["id"], auto_active=True)
    rnd = core.open_round(con, pool, 100000_00)
    p = core.add_proposal(con, rnd["id"], lead["id"], title=f"Scooter for {pool}", text="A scooter to share.", ideal_paise=50000_00, lead_id=lead["id"], payee_upi=f"vendor-{pool}@okbank")
    with db.tx(con):
        con.execute("INSERT INTO payouts (id,round_id,proposal_id,payee_upi,amount_paise,kind,status,created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (f"po_{pool}", rnd["id"], p["id"], f"vendor-{pool}@okbank", 50000_00, "vendor", "queued", db.now()))
    tre[pool], pay[pool] = t, f"po_{pool}"

# --- a treasurer sees and pays their own pool's queue, and nothing of the other's -------------------------------------
P, Q = client(tre["pool-p"]["id"]), client(tre["pool-q"]["id"])
r = P.get("/treasury"); assert r.status_code == 200 and "vendor-pool-p@okbank" in r.text and "vendor-pool-q@okbank" not in r.text
r = Q.get("/treasury"); assert r.status_code == 200 and "vendor-pool-q@okbank" in r.text and "vendor-pool-p@okbank" not in r.text
assert Q.get(f"/pay/{pay['pool-p']}").status_code == 404 and P.get(f"/pay/{pay['pool-p']}").status_code == 200
assert Q.post("/treasury/paid", data={"payout_id": pay["pool-p"], "reference": "made-up"}, follow_redirects=False).status_code == 404
assert db.row(con.execute("SELECT status FROM payouts WHERE id=?", (pay["pool-p"],)).fetchone())["status"] == "queued"
assert Q.post("/treasury/paid", data={"payout_id": "po_nothing", "reference": "x"}, follow_redirects=False).status_code == 404      # was a 500
assert core.payout_queue_for(con, tre["pool-q"]["id"])[0]["id"] == pay["pool-q"] and len(core.payout_queue_for(con, tre["pool-q"]["id"])) == 1

# --- a POST that carries the session cookie from another site is refused; the site's own pages and plain clients are not
h = {"origin": "https://evil.example"}
assert P.post("/treasury/paid", data={"payout_id": pay["pool-p"], "reference": "x"}, headers=h, follow_redirects=False).status_code == 403
assert P.post("/treasury/paid", data={"payout_id": pay["pool-p"], "reference": "x"}, headers={"origin": "https://sub.commons.example"}, follow_redirects=False).status_code == 403
assert db.row(con.execute("SELECT status FROM payouts WHERE id=?", (pay["pool-p"],)).fetchone())["status"] == "queued"
assert P.post("/treasury/paid", data={"payout_id": pay["pool-p"], "reference": "UTR1"}, headers={"origin": "https://commons.example"}, follow_redirects=False).status_code == 303
assert db.row(con.execute("SELECT status, reference FROM payouts WHERE id=?", (pay["pool-p"],)).fetchone())["reference"] == "UTR1"
assert Q.post("/treasury/paid", data={"payout_id": pay["pool-q"], "reference": "UTR2"}, follow_redirects=False).status_code == 303          # no Origin header at all: allowed
assert client().post("/contact", json={"name": "x"}, headers=h).status_code != 403                                                       # no cookie: not this rule's business

# --- no API listing, no framing, and the session cookie only over https ------------------------------------------------
anon = client()
assert anon.get("/docs").status_code == 404 and anon.get("/openapi.json").status_code == 404 and anon.get("/redoc").status_code == 404
assert anon.get("/privacy").headers.get("x-frame-options") == "DENY"
resp = web._set_session(web.RedirectResponse("/"), "m_x")
assert "secure" in resp.headers["set-cookie"].lower() and "httponly" in resp.headers["set-cookie"].lower()

print("HARDENING OK · payout queue per treasurer · unknown payout 404 · cross-site POST with the cookie refused · no API listing · no framing · Secure cookie")
