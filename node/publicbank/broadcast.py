"""
Idempotent, approval-gated WhatsApp template broadcasts for a pool's businesses.

Every send is dry-run by default and computes an `approval_hash` over `(campaign, template, node_id, phone, params, payloads)`.
Live sends (`dry_run=False`) require a pool coordinator or treasurer as `approved_by` and a matching `approval_hash`,
claim `(campaign, node_id)` with `status='sending'` inside `db.tx` before dispatch, and never auto-resend `'sent'` or
`'unknown'` rows. Unconfigured WhatsApp or explicit `('refused', reason)` returns record `status='failed'` (retryable);
ambiguous post-dispatch failures (timeouts, bare False, exceptions) record `status='unknown'` and surface in
`needs_check` with phone numbers scrubbed from `detail`.
"""
from __future__ import annotations

from contextlib import nullcontext
import hashlib
import inspect
import json
import re
from typing import Any, Callable

from . import core, templates, whatsapp
from .db import now, row, rows, tx

_PHONE_RE = re.compile(r"\+?\d[\d\s\-]{5,16}\d")


def _scrub_phones(text: str, phones: list[str] | tuple[str, ...] = ()) -> str:
    out = str(text or "")
    for ph in phones:
        digits = re.sub(r"\D", "", str(ph or ""))
        if not digits:
            continue
        for pat in (str(ph), digits, "+" + digits, digits[-10:]):
            if len(pat) >= 6:
                out = out.replace(pat, "[phone]")
    return _PHONE_RE.sub("[phone]", out)[:500]


def _template_spec(name: str) -> tuple[dict, int]:
    t = next((x for x in templates.TEMPLATES if x["name"] == name), None)
    if not t:
        raise core.PBError("unknown_template", name)
    n_params = len(re.findall(r"\{\{(\d+)\}\}", t["body"]))
    return t, n_params


def _wa_configured() -> bool:
    fn = getattr(whatsapp, "configured", None)
    if callable(fn):
        return bool(fn())
    return bool(getattr(whatsapp, "TOKEN", "")) and getattr(whatsapp, "sender", None) is not None


def _resolve_params(params: Any, recipient: dict, expected: int, template: str) -> list[str]:
    raw = params(recipient) if callable(params) else params
    if isinstance(raw, (str, bytes)):
        raise core.PBError("bad_template_params", f"{template} params must be a sequence")
    out = [str(x) for x in raw]
    if len(out) != expected:
        raise core.PBError("bad_template_params", f"{template} expects {expected} params, got {len(out)}")
    return out


def _resolve_payloads(payloads: Any, recipient: dict) -> dict[str, str] | None:
    if payloads is None:
        return None
    val = payloads(recipient) if callable(payloads) else payloads
    return {str(k): str(v) for k, v in val.items()} if val else None


def _con_lock(con):
    return getattr(con, "lock", None) or nullcontext()


def recipients(
    con,
    pool_id: str,
    *,
    node_ids: list[str] | tuple[str, ...] | None = None,
    verified_only: bool = True,
) -> list[dict]:
    """Eligible child business recipients for a pool, ordered by node_id."""
    with _con_lock(con):
        core.get_node(con, pool_id)
        kids = core.children(con, pool_id)
        if node_ids is not None:
            by_id = {k["id"]: k for k in kids}
            selected = []
            for nid in sorted(set(node_ids)):
                if nid not in by_id:
                    raise core.PBError("not_a_child", nid)
                selected.append(by_id[nid])
            kids = selected

        out = []
        for k in kids:
            app = core.application_of_node(con, k["id"])
            if verified_only and app is not None and app["status"] != "verified":
                continue
            coords = rows(con.execute(
                """SELECT m.* FROM members m JOIN memberships ms ON ms.member_id=m.id
                   WHERE ms.node_id=? AND ms.role IN ('coordinator','treasurer') AND ms.status='active'
                   ORDER BY CASE ms.role WHEN 'coordinator' THEN 0 ELSE 1 END, ms.joined_at, m.id""",
                (k["id"],),
            ).fetchall())
            coord_phone = next((c for c in coords if c.get("wa_phone")), None)
            raw_phone = (coord_phone["wa_phone"] if coord_phone else None) or (app["phone"] if app else None)
            phone = core.normalize_phone(raw_phone) if raw_phone else ""
            if not phone:
                continue
            opted_out = bool(con.execute(
                "SELECT 1 FROM members WHERE wa_phone=? AND wa_opt_in_at IS NULL AND wa_last_in_at IS NOT NULL",
                (phone,),
            ).fetchone())
            if opted_out:
                continue
            out.append({
                "node_id": k["id"],
                "node": k,
                "phone": phone,
                "member": coord_phone or (coords[0] if coords else None),
                "application": app,
            })
        return out


def approval_hash_for(campaign: str, template: str, items: list[dict]) -> str:
    """Canonical SHA-256 over (campaign, template, node_id, phone, params, payloads)."""
    payload = [
        [
            campaign,
            template,
            it["node_id"],
            it["phone"],
            [str(p) for p in it["params"]],
            sorted((str(k), str(v)) for k, v in (it.get("payloads") or {}).items()),
        ]
        for it in sorted(items, key=lambda x: x["node_id"])
    ]
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _claim(con, campaign: str, node_id: str, phone: str, template: str, approved_by: str) -> bool:
    """Atomically claim a recipient for sending; only fresh or retryable ('failed') rows succeed."""
    ts = now()
    with tx(con):
        c1 = con.execute(
            """INSERT OR IGNORE INTO broadcast_log
               (campaign, node_id, phone, template, status, approved_by, resolved_by, detail, sent_at)
               VALUES (?, ?, ?, ?, 'sending', ?, NULL, NULL, ?)""",
            (campaign, node_id, phone, template, approved_by, ts),
        )
        if c1.rowcount == 1:
            return True
        c2 = con.execute(
            """UPDATE broadcast_log
               SET status='sending', phone=?, template=?, approved_by=?, detail=NULL, sent_at=?
               WHERE campaign=? AND node_id=? AND status='failed'""",
            (phone, template, approved_by, ts, campaign, node_id),
        )
        return c2.rowcount == 1


def _set_status(con, campaign: str, node_id: str, status: str, detail: str | None = None) -> None:
    with tx(con):
        con.execute(
            "UPDATE broadcast_log SET status=?, detail=?, sent_at=? WHERE campaign=? AND node_id=?",
            (status, detail, now(), campaign, node_id),
        )


def _call_send_template(phone: str, template: str, params_list: list[str], payloads_dict: dict[str, str] | None, member: dict | None) -> Any:
    send_fn = whatsapp.send_template
    try:
        sig = inspect.signature(send_fn)
        accepts_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        pmap = sig.parameters
    except (TypeError, ValueError):
        accepts_kw, pmap = False, {}
    kw: dict[str, Any] = {}
    if payloads_dict is not None and (accepts_kw or "payloads" in pmap):
        kw["payloads"] = payloads_dict
    if member is not None and (accepts_kw or "member" in pmap):
        kw["member"] = member
    return send_fn(phone, template, params_list, **kw)


def needs_check(con, pool_id: str | None = None, campaign: str | None = None) -> list[dict]:
    """Rows whose delivery state could not be confirmed ('unknown' or crashed 'sending'), with phones scrubbed from detail."""
    q = ["SELECT b.*, n.name AS node_name FROM broadcast_log b JOIN nodes n ON n.id=b.node_id WHERE b.status IN ('unknown','sending')"]
    args: list[Any] = []
    if pool_id is not None:
        q.append("AND n.parent_id=?")
        args.append(pool_id)
    if campaign is not None:
        q.append("AND b.campaign=?")
        args.append(campaign)
    q.append("ORDER BY b.sent_at, b.node_id")
    with _con_lock(con):
        out = rows(con.execute(" ".join(q), tuple(args)).fetchall())
    for r in out:
        r["detail"] = _scrub_phones(r.get("detail") or "", [r.get("phone") or ""]) if r.get("detail") else None
    return out


def resolve_needs_check(
    con,
    pool_id: str,
    campaign: str,
    node_id: str,
    *,
    actor_member_id: str,
    outcome: str,
) -> dict:
    """Resolve an 'unknown' or crashed 'sending' broadcast_log entry as 'sent' or retryable ('retry' -> 'failed')."""
    if outcome not in ("sent", "retry"):
        raise core.PBError("bad_outcome", str(outcome))
    with _con_lock(con):
        core.get_node(con, pool_id)
        node = core.get_node(con, node_id)
        if node.get("parent_id") != pool_id:
            raise core.PBError("not_a_child", node_id)
        if not core.is_role(con, pool_id, actor_member_id, ("coordinator", "treasurer")):
            raise core.PBError("not_coordinator")
        existing = row(con.execute("SELECT * FROM broadcast_log WHERE campaign=? AND node_id=?", (campaign, node_id)).fetchone())
        if not existing:
            raise core.PBError("broadcast_not_found")
        if existing["status"] not in ("unknown", "sending"):
            raise core.PBError("not_needs_check", existing["status"])
        ts = now()
        if outcome == "retry" and existing["status"] == "sending" and (ts - int(existing.get("sent_at") or 0)) < 60:
            raise core.PBError("send_in_flight")
        new_status = "sent" if outcome == "sent" else "failed"
        with tx(con):
            if outcome == "retry":
                cur = con.execute(
                    """UPDATE broadcast_log SET status=?, resolved_by=?, detail=?
                       WHERE campaign=? AND node_id=? AND (status='unknown' OR (status='sending' AND COALESCE(sent_at, 0) <= ?))""",
                    (new_status, actor_member_id, f"resolved:{outcome}", campaign, node_id, ts - 60),
                )
            else:
                cur = con.execute(
                    """UPDATE broadcast_log SET status=?, resolved_by=?, detail=?
                       WHERE campaign=? AND node_id=? AND status IN ('unknown','sending')""",
                    (new_status, actor_member_id, f"resolved:{outcome}", campaign, node_id),
                )
            if cur.rowcount != 1:
                raise core.PBError("not_needs_check")
        return row(con.execute("SELECT * FROM broadcast_log WHERE campaign=? AND node_id=?", (campaign, node_id)).fetchone())


def run(
    con,
    pool_id: str,
    campaign: str,
    template: str,
    params: list[str] | tuple[str, ...] | Callable[[dict], list[str]] = (),
    *,
    dry_run: bool = True,
    approved_by: str | None = None,
    approval_hash: str | None = None,
    node_ids: list[str] | tuple[str, ...] | None = None,
    verified_only: bool = True,
    payloads: dict[str, str] | Callable[[dict], dict[str, str]] | None = None,
) -> dict:
    """Preview (dry_run=True) or execute (dry_run=False) a WhatsApp template broadcast to a pool's businesses."""
    if not campaign or not str(campaign).strip():
        raise core.PBError("bad_campaign")
    campaign = str(campaign).strip()
    _, expected_params = _template_spec(template)
    if not callable(params):
        if isinstance(params, (str, bytes)):
            raise core.PBError("bad_template_params", f"{template} params must be a sequence")
        if len(list(params)) != expected_params:
            raise core.PBError("bad_template_params", f"{template} expects {expected_params} params")

    recs = recipients(con, pool_id, node_ids=node_ids, verified_only=verified_only)
    plan = []
    for r in recs:
        p_list = _resolve_params(params, r, expected_params, template)
        pl_dict = _resolve_payloads(payloads, r)
        plan.append({**r, "params": p_list, "payloads": pl_dict})

    expected_hash = approval_hash_for(campaign, template, plan)

    if dry_run:
        with _con_lock(con):
            existing = {
                x["node_id"]: x["status"]
                for x in rows(con.execute("SELECT node_id, status FROM broadcast_log WHERE campaign=?", (campaign,)).fetchall())
            }
        nc = needs_check(con, pool_id, campaign)
        return {
            "campaign": campaign,
            "pool_id": pool_id,
            "template": template,
            "dry_run": True,
            "approval_hash": expected_hash,
            "recipients": len(plan),
            "sent": 0,
            "failed": 0,
            "unknown": 0,
            "skipped": 0,
            "needs_check": len(nc),
            "needs_check_rows": nc,
            "items": [
                {
                    "node_id": it["node_id"],
                    "phone_last4": it["phone"][-4:],
                    "params": it["params"],
                    "payloads": it["payloads"],
                    "status": existing.get(it["node_id"], "pending"),
                }
                for it in plan
            ],
        }

    with _con_lock(con):
        if not approved_by or not core.is_role(con, pool_id, approved_by, ("coordinator", "treasurer")):
            raise core.PBError("not_coordinator")
    if not approval_hash:
        raise core.PBError("approval_required")
    if approval_hash != expected_hash:
        raise core.PBError("approval_mismatch")

    sent_n = failed_n = unknown_n = skipped_n = 0
    for it in plan:
        if not _claim(con, campaign, it["node_id"], it["phone"], template, approved_by):
            skipped_n += 1
            continue
        if not _wa_configured():
            _set_status(con, campaign, it["node_id"], "failed", "whatsapp_not_configured")
            failed_n += 1
            continue
        try:
            res = _call_send_template(it["phone"], template, it["params"], it["payloads"], it["member"])
        except Exception as e:
            _set_status(con, campaign, it["node_id"], "unknown", _scrub_phones(f"{type(e).__name__}: {e}", [it["phone"]]))
            unknown_n += 1
            continue

        if res is True or (isinstance(res, tuple) and len(res) >= 1 and res[0] == "sent"):
            _set_status(con, campaign, it["node_id"], "sent", None)
            sent_n += 1
        elif isinstance(res, tuple) and len(res) >= 1 and res[0] == "refused":
            reason = res[1] if len(res) > 1 else "refused"
            _set_status(con, campaign, it["node_id"], "failed", _scrub_phones(f"refused: {reason}", [it["phone"]]))
            failed_n += 1
        else:
            _set_status(con, campaign, it["node_id"], "unknown", "send_template_returned_false")
            unknown_n += 1

    nc = needs_check(con, pool_id, campaign)
    return {
        "campaign": campaign,
        "pool_id": pool_id,
        "template": template,
        "dry_run": False,
        "approval_hash": expected_hash,
        "recipients": len(plan),
        "sent": sent_n,
        "failed": failed_n,
        "unknown": unknown_n,
        "skipped": skipped_n,
        "needs_check": len(nc),
        "needs_check_rows": nc,
    }
