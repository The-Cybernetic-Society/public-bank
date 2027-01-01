"""
SQLite store for a Public Bank node service.

One service can host many nodes (a residency, a village pool, a standing node).
Every table that holds a person references `members`, which records HOW the
person was verified (`verified_by`), so the identity layer can change under a
node without touching anything else.

Money is integer paise (₹ × 100). Amount fields never hold floats.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Any, Iterator

DB_PATH = os.environ.get("PB_DB", os.path.join(os.path.dirname(__file__), "..", "publicbank.sqlite"))
# Production: set DATABASE_URL (postgres://...) and the same schema is created there. Column types below are
# chosen to be valid in both engines: TEXT, BIGINT (64-bit in both), no AUTOINCREMENT, no engine-specific JSON.

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS nodes (
  id            TEXT PRIMARY KEY,            -- slug, e.g. 'goa-2026/residency-x'
  name          TEXT NOT NULL,
  kind          TEXT NOT NULL DEFAULT 'group',   -- group | pool | standing
  parent_id     TEXT REFERENCES nodes(id),   -- the super-node this node contributes to, if any
  levy_pct      BIGINT NOT NULL DEFAULT 0,  -- % of pot sent up to parent each round
  ratify_rule   TEXT NOT NULL DEFAULT 'approval_60',
  ratify_pct    BIGINT NOT NULL DEFAULT 60,
  allocation_rule TEXT NOT NULL DEFAULT 'mes',
  charter_at    BIGINT,                      -- when this node's coordinator accepted its parent's charter
  pool_vote     TEXT NOT NULL DEFAULT 'members',  -- in this node's rounds: 'members' (everyone in the tree) | 'nodes' (one ballot per child, by its coordinator)
  match_pct     BIGINT NOT NULL DEFAULT 0,  -- >0: this node's pot matches children's contributions by this % (500 = 5x), capped at the pot
  cosign_min    BIGINT NOT NULL DEFAULT 0,
  pool_ratify   TEXT NOT NULL DEFAULT 'every', -- every: each child must pass | majority: more than half of the children that voted pass  -- child nodes that must co-sign a proposal in this node's round before it is eligible
  place_id      TEXT,                        -- the local body (places.py id) this node sits in, for the map; set from the application
  created_at    BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS rounds (
  id            TEXT PRIMARY KEY,
  node_id       TEXT NOT NULL REFERENCES nodes(id),
  budget_paise  BIGINT NOT NULL,
  status        TEXT NOT NULL DEFAULT 'proposals',  -- proposals | ballots | plans | ratifying | ratified | failed | paid | closed
  opens_at      BIGINT NOT NULL,
  proposals_close_at BIGINT,
  ballots_close_at   BIGINT,
  closes_at     BIGINT,
  cap_at_ideal  BIGINT NOT NULL DEFAULT 1,
  winner_plan_id TEXT,
  ballot_kind   TEXT NOT NULL DEFAULT 'points',     -- points | ticks
  created_at    BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS members (
  id            TEXT PRIMARY KEY,            -- internal person id (uuid)
  display       TEXT,                        -- a first name or handle the person chose to show; may be NULL
  telegram_id   BIGINT UNIQUE,              -- numeric Telegram user id, if linked
  edgeos_human_id TEXT UNIQUE,               -- if signed in with Edge City
  village_subject TEXT UNIQUE,               -- X-Village-Subject from the mini-app dispatcher, if used
  upi_id        TEXT,                        -- only for leads who receive payouts; never shown publicly
  wa_phone      TEXT UNIQUE,                 -- WhatsApp number (E.164 digits, no +), if that is how they joined
  wa_opt_in_at  BIGINT,                      -- first inbound WhatsApp message (their opt-in)
  wa_last_in_at BIGINT,                      -- last inbound WhatsApp message (24h free-reply window)
  verified_by   TEXT NOT NULL,               -- deeplink | coordinator | edgeos_login | miniapp | whatsapp
  created_at    BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS memberships (
  node_id       TEXT NOT NULL REFERENCES nodes(id),
  member_id     TEXT NOT NULL REFERENCES members(id),
  role          TEXT NOT NULL DEFAULT 'member',   -- member | coordinator | treasurer
  status        TEXT NOT NULL DEFAULT 'pending',  -- pending | active | removed
  approved_by   TEXT REFERENCES members(id),
  joined_at     BIGINT NOT NULL,
  PRIMARY KEY (node_id, member_id)
);

CREATE TABLE IF NOT EXISTS proposals (
  id            TEXT PRIMARY KEY,
  round_id      TEXT NOT NULL REFERENCES rounds(id),
  title         TEXT NOT NULL,
  text          TEXT NOT NULL,
  min_paise     BIGINT NOT NULL DEFAULT 0,
  ideal_paise   BIGINT NOT NULL,
  lead_id       TEXT REFERENCES members(id),     -- must be set before the list freezes
  source        TEXT NOT NULL DEFAULT 'human',   -- human | agent | twin
  cosign_nodes  TEXT NOT NULL DEFAULT '[]',      -- JSON list of node ids (super-node proposals)
  payee_upi     TEXT,                            -- the vendor's UPI id: the treasurer pays them directly
  payee_name    TEXT,
  scheme_json   TEXT,                            -- JSON: a government scheme that could carry part of this (schemes.co_funding), if one matched
  status        TEXT NOT NULL DEFAULT 'draft',   -- draft | eligible | withdrawn | merged
  created_by    TEXT REFERENCES members(id),
  created_at    BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS offers (
  id            TEXT PRIMARY KEY,
  node_id       TEXT NOT NULL REFERENCES nodes(id),
  member_id     TEXT NOT NULL REFERENCES members(id),
  what          TEXT NOT NULL,
  quantity      BIGINT NOT NULL DEFAULT 1,
  unit          TEXT NOT NULL DEFAULT 'items',
  scope         TEXT NOT NULL DEFAULT 'node',    -- node | network | public
  status        TEXT NOT NULL DEFAULT 'offered', -- offered | confirmed | used | withdrawn
  created_at    BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS ballots (
  round_id      TEXT NOT NULL REFERENCES rounds(id),
  member_id     TEXT NOT NULL REFERENCES members(id),
  points        TEXT NOT NULL,                   -- JSON {proposal_id: int}, sums to 100 (unspent allowed under key "_unspent")
  revision      BIGINT NOT NULL DEFAULT 1,
  submitted_at  BIGINT NOT NULL,
  PRIMARY KEY (round_id, member_id)
);

CREATE TABLE IF NOT EXISTS tick_ballots (
  round_id      TEXT NOT NULL REFERENCES rounds(id),
  member_id     TEXT NOT NULL REFERENCES members(id),
  picks         TEXT NOT NULL,                   -- JSON list of ticked proposal_ids
  revision      BIGINT NOT NULL DEFAULT 1,
  submitted_at  BIGINT NOT NULL,
  PRIMARY KEY (round_id, member_id)
);

CREATE TABLE IF NOT EXISTS plans (
  id            TEXT PRIMARY KEY,
  round_id      TEXT NOT NULL REFERENCES rounds(id),
  rule          TEXT NOT NULL,                   -- mes | nash | utilitarian | maximin
  amounts       TEXT NOT NULL,                   -- JSON {proposal_id: paise}
  receipts      TEXT NOT NULL DEFAULT '{}',      -- JSON {member_id: {proposal_id: paise}} (mes only)
  valid         BIGINT NOT NULL DEFAULT 1,
  notes         TEXT NOT NULL DEFAULT '[]',
  computed_at   BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS rankings (
  round_id      TEXT NOT NULL REFERENCES rounds(id),
  member_id     TEXT NOT NULL REFERENCES members(id),
  ranking       TEXT NOT NULL,                   -- JSON [plan_id, ...] best first
  submitted_at  BIGINT NOT NULL,
  PRIMARY KEY (round_id, member_id)
);

CREATE TABLE IF NOT EXISTS ratifications (
  round_id      TEXT NOT NULL REFERENCES rounds(id),
  plan_id       TEXT NOT NULL REFERENCES plans(id),
  member_id     TEXT NOT NULL REFERENCES members(id),
  verdict       TEXT NOT NULL,                   -- approve | reject
  submitted_at  BIGINT NOT NULL,
  PRIMARY KEY (round_id, member_id)
);

CREATE TABLE IF NOT EXISTS decisions (
  id            TEXT PRIMARY KEY,
  round_id      TEXT NOT NULL REFERENCES rounds(id),
  plan_id       TEXT REFERENCES plans(id),
  verdict       TEXT NOT NULL,                   -- ratified | failed
  rule          TEXT NOT NULL,
  approvals     BIGINT NOT NULL,
  rejections    BIGINT NOT NULL,
  eligible      BIGINT NOT NULL,
  ballot_hash   TEXT NOT NULL,                   -- sha256 over the canonical ballot set
  detail        TEXT,                            -- JSON per-child tallies for a pool round: {child_id: {eligible, approvals, rejections, ok}}
  decided_at    BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS payouts (
  id            TEXT PRIMARY KEY,
  round_id      TEXT NOT NULL REFERENCES rounds(id),
  proposal_id   TEXT NOT NULL REFERENCES proposals(id),
  payee_member_id TEXT REFERENCES members(id),   -- the lead (reimbursement) or NULL for a direct vendor payment
  payee_upi     TEXT,                            -- vendor UPI id if paying a vendor directly
  amount_paise  BIGINT NOT NULL,
  kind          TEXT NOT NULL DEFAULT 'reimbursement',  -- reimbursement | vendor
  status        TEXT NOT NULL DEFAULT 'queued',  -- queued | sent | paid | receipt_ok | void
  reference     TEXT,                            -- UPI/IMPS reference once paid
  receipt_note  TEXT,
  created_at    BIGINT NOT NULL,
  paid_at       BIGINT
);

CREATE TABLE IF NOT EXISTS contributions (
  id            TEXT PRIMARY KEY,
  from_node_id  TEXT NOT NULL REFERENCES nodes(id),
  to_node_id    TEXT NOT NULL REFERENCES nodes(id),
  round_id      TEXT REFERENCES rounds(id),      -- the child's round the money left (a levy), if any
  to_round_id   TEXT REFERENCES rounds(id),      -- the parent's round the money arrived in
  amount_paise  BIGINT NOT NULL,
  created_at    BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS needs (
  id            TEXT PRIMARY KEY,
  node_id       TEXT NOT NULL REFERENCES nodes(id),
  member_id     TEXT NOT NULL REFERENCES members(id),
  text          TEXT NOT NULL,                   -- one thing this business/group needs, in its own words
  status        TEXT NOT NULL DEFAULT 'open',    -- open | drafted (the twin turned it into a draft proposal)
  created_at    BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS applications (
  id            TEXT PRIMARY KEY,
  pool_id       TEXT NOT NULL REFERENCES nodes(id),
  node_id       TEXT REFERENCES nodes(id),      -- the business node made for it
  business      TEXT NOT NULL,
  applicant     TEXT NOT NULL,                  -- the person who filled the form
  role          TEXT NOT NULL,                  -- owner | manager | staff
  phone         TEXT NOT NULL,                  -- WhatsApp number as typed, digits; never exported, never shown publicly
  about         TEXT,                           -- what the business does and where
  challenge     TEXT,                           -- what the business needs help with most
  team_size     BIGINT,
  need          TEXT,                           -- one thing to buy or run together; copied into `needs` when the owner joins
  share         TEXT,
  contribute    TEXT,                           -- yes | maybe | no: would put in a small amount
  consent       BIGINT NOT NULL DEFAULT 0,      -- anonymised research
  address       TEXT,                           -- house number, lane or landmark, as typed; never exported, never shown publicly
  pin           TEXT,                           -- six-digit pin code, if given
  place_id      TEXT,                           -- the local body it resolves to (places.py id); copied to the node, shown on the map once verified
  registrations TEXT,                           -- what the business holds, comma-separated: udyam | startup | gst | none (the business twin's entry tickets)
  owner_tags    TEXT,                           -- unused: the form asks nothing about who the owner is (kept for a later, consented source); never public
  age_band      TEXT,                           -- new (under a year) | young (1-5 years) | established
  token         TEXT,                           -- the join_coord token minted for the owner
  status        TEXT NOT NULL DEFAULT 'new',    -- new | joined (the owner tapped the card)
  created_at    BIGINT NOT NULL,
  updated_at    BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS value_vectors (
  id            TEXT PRIMARY KEY,
  node_id       TEXT NOT NULL REFERENCES nodes(id),
  member_id     TEXT NOT NULL REFERENCES members(id),
  phase         TEXT NOT NULL DEFAULT 'before',  -- before | after: the same questions, before the first round and after one
  vector        TEXT NOT NULL,                   -- JSON {dimension: 1..10}
  created_at    BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS tokens (
  token         TEXT PRIMARY KEY,
  kind          TEXT NOT NULL,                   -- join | ballot | ratify | login
  node_id       TEXT,
  round_id      TEXT,
  member_id     TEXT,
  expires_at    BIGINT NOT NULL,
  used_at       BIGINT
);

CREATE TABLE IF NOT EXISTS bot_state (
  telegram_id   BIGINT PRIMARY KEY,              -- a resident part-way through a bot conversation
  state         TEXT NOT NULL,                   -- the question the bot asked last
  data          TEXT NOT NULL DEFAULT '{}',      -- JSON answers so far, deleted when the conversation ends
  updated_at    BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS wa_state (
  phone         TEXT PRIMARY KEY,              -- a WhatsApp member part-way through a conversation
  state         TEXT NOT NULL,
  data          TEXT NOT NULL DEFAULT '{}',
  updated_at    BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS otp (
  phone         TEXT PRIMARY KEY,              -- the WhatsApp number a sign-in code went to (E.164 digits)
  code_hash     TEXT NOT NULL,                 -- sha256(secret, phone, code); the code itself is never stored
  expires_at    BIGINT NOT NULL,
  attempts      BIGINT NOT NULL DEFAULT 0,     -- wrong guesses against this code
  sends         TEXT NOT NULL DEFAULT '[]',    -- JSON list of send times, for the per-phone limit
  updated_at    BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS twin_answers (
  id            TEXT PRIMARY KEY,
  member_id     TEXT NOT NULL REFERENCES members(id),
  node_id       TEXT REFERENCES nodes(id),
  kind          TEXT NOT NULL,                 -- the question's kind: use | leftover | ...
  key           TEXT NOT NULL,                 -- what it was about (a proposal id, a round id)
  answer        TEXT NOT NULL,
  created_at    BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS interviews (
  id            TEXT PRIMARY KEY,
  pool_id       TEXT,
  node_id       TEXT,                          -- the business; NULL for a rehearsal by whoever runs the pool
  member_id     TEXT NOT NULL REFERENCES members(id),
  status        TEXT NOT NULL DEFAULT 'open',  -- open (talking) | confirmed (finished; the record is in `confirmed`)
  rehearsal     BIGINT NOT NULL DEFAULT 0,     -- 1: TRY TALK, kept out of the study and of every vector
  model         TEXT,                          -- the model that asked the questions
  read_model    TEXT,                          -- the model that made the reading
  sliders_before TEXT,                         -- JSON: the owner's own slider values when the conversation began (never shown to either model)
  reading_first TEXT,                          -- JSON: the reading as first made, before any correction
  reading       TEXT,                          -- JSON: the reading as it now stands
  confirmed     TEXT,                          -- JSON: the reading the owner said yes to
  salience      TEXT,                          -- unused since 20 Dec (the earlier conversation's last question)
  revisions     BIGINT NOT NULL DEFAULT 0,     -- how many times the owner corrected it
  created_at    BIGINT NOT NULL,
  updated_at    BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS interview_turns (
  id            TEXT PRIMARY KEY,
  interview_id  TEXT NOT NULL REFERENCES interviews(id),
  n             BIGINT NOT NULL,
  role          TEXT NOT NULL,                 -- ai | owner
  text          TEXT NOT NULL,                 -- typed, or a voice note's transcript
  via           TEXT NOT NULL DEFAULT 'text',  -- text | voice
  created_at    BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS no_quotes (         -- a business whose words are never quoted and whose answers are not passed on one by one
  node_id       TEXT PRIMARY KEY,
  member_id     TEXT NOT NULL REFERENCES members(id),
  created_at    BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS alarms (            -- "something is wrong", from any business, straight to whoever audits
  id            TEXT PRIMARY KEY,
  pool_id       TEXT,
  node_id       TEXT,
  member_id     TEXT NOT NULL REFERENCES members(id),
  text          TEXT NOT NULL,
  via           TEXT NOT NULL DEFAULT 'text',
  status        TEXT NOT NULL DEFAULT 'open',  -- open | heard
  created_at    BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_calls (
  id            TEXT PRIMARY KEY,
  purpose       TEXT NOT NULL,                 -- interview_turn | interview_read | interview_revise | draft | ask
  ref           TEXT,                          -- what it was for: an interview id, a pool id (draft), a member id (ask)
  model         TEXT NOT NULL,
  request       TEXT NOT NULL,                 -- JSON {system, messages}: exactly what was sent
  response      TEXT NOT NULL,                 -- exactly what came back, or why nothing did
  ms            BIGINT NOT NULL,
  ok            BIGINT NOT NULL DEFAULT 0,
  tokens_in     BIGINT NOT NULL DEFAULT 0,
  tokens_out    BIGINT NOT NULL DEFAULT 0,
  micros        BIGINT NOT NULL DEFAULT 0,     -- what the call cost, in millionths of a US dollar, at the published price (aicost.py)
  estimated     BIGINT NOT NULL DEFAULT 0,     -- 1: the provider gave no token counts, so they were estimated from length
  created_at    BIGINT NOT NULL,
  served_model  TEXT,                          -- the model that actually wrote the reply, as the provider named it; NULL = not recorded
  fallback      BIGINT                         -- 1: the asked-for model declined and another answered; 0: it did not; NULL = not recorded
);

CREATE TABLE IF NOT EXISTS wa_choices (
  phone         TEXT PRIMARY KEY,              -- a transport without tappable buttons (Twilio) sent these as a numbered list
  options       TEXT NOT NULL DEFAULT '[]',    -- JSON list of the button ids, in the order shown ("2" picks the second)
  updated_at    BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS intake_questions (
  id            TEXT PRIMARY KEY,
  pool_id       TEXT NOT NULL REFERENCES nodes(id),
  kind          TEXT NOT NULL,                 -- intake (the first interview's script) | group (asked of every business) | proposal (a pressure test)
  key           TEXT NOT NULL,                 -- intake: the script key; otherwise the question's own id
  text          TEXT NOT NULL,
  proposal_id   TEXT,                          -- kind=proposal: the proposal being tested
  position      BIGINT NOT NULL DEFAULT 0,     -- order within the interview
  status        TEXT NOT NULL DEFAULT 'open',  -- open | closed
  asked_by      TEXT,                          -- member id; NULL for the script
  created_at    BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS intake_answers (
  id            TEXT PRIMARY KEY,
  question_id   TEXT NOT NULL REFERENCES intake_questions(id),
  node_id       TEXT NOT NULL REFERENCES nodes(id),     -- the business that answered: one answer per business per question
  member_id     TEXT NOT NULL REFERENCES members(id),   -- who said it; never shown, to members or to the public
  text          TEXT NOT NULL,                 -- typed, or the transcript of a voice note (the audio is not kept)
  via           TEXT NOT NULL DEFAULT 'text',  -- text | voice
  created_at    BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS invite_log (           -- the first message to each business (invite.py): one row per business per campaign
  campaign      TEXT NOT NULL,
  node_id       TEXT NOT NULL REFERENCES nodes(id),
  phone         TEXT NOT NULL,
  status        TEXT NOT NULL,                  -- sending | sent | failed | unknown
  detail        TEXT,
  by_member     TEXT,
  at            BIGINT NOT NULL,
  PRIMARY KEY (campaign, node_id)
);
CREATE TABLE IF NOT EXISTS idempotency (
  key           TEXT PRIMARY KEY,
  response      TEXT NOT NULL,
  created_at    BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS broadcast_log (
  campaign      TEXT NOT NULL,
  node_id       TEXT NOT NULL REFERENCES nodes(id),
  phone         TEXT NOT NULL,
  template      TEXT NOT NULL,
  status        TEXT NOT NULL,                 -- sending | sent | failed | unknown
  approved_by   TEXT REFERENCES members(id),
  resolved_by   TEXT REFERENCES members(id),
  detail        TEXT,
  sent_at       BIGINT NOT NULL,
  PRIMARY KEY (campaign, node_id)
);

CREATE TABLE IF NOT EXISTS interview_summaries (
  id               TEXT PRIMARY KEY,
  interview_id     TEXT NOT NULL UNIQUE REFERENCES interviews(id),
  pool_id          TEXT NOT NULL REFERENCES nodes(id),
  node_id          TEXT NOT NULL REFERENCES nodes(id),
  public_summary   TEXT NOT NULL,
  consent_question TEXT NOT NULL,
  status           TEXT NOT NULL DEFAULT 'pending_consent',
  approved_by      TEXT REFERENCES members(id),
  created_at       BIGINT NOT NULL,
  updated_at       BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS idea_drafts (
  id                 TEXT PRIMARY KEY,
  pool_id            TEXT NOT NULL REFERENCES nodes(id),
  round_id           TEXT NOT NULL REFERENCES rounds(id),
  title              TEXT NOT NULL,
  norm_title         TEXT NOT NULL,
  text               TEXT NOT NULL,
  cost_paise         BIGINT NOT NULL DEFAULT 0,
  lead_node_id       TEXT REFERENCES nodes(id),
  lead_consented_by  TEXT REFERENCES members(id),
  lead_consent_hash  TEXT,
  usage_rule         TEXT NOT NULL DEFAULT '',
  supporting_nodes   TEXT NOT NULL DEFAULT '[]',
  source_summary_ids TEXT NOT NULL DEFAULT '[]',
  input_summary_ids  TEXT NOT NULL DEFAULT '[]',
  status             TEXT NOT NULL DEFAULT 'pending_approval',
  approved_by        TEXT REFERENCES members(id),
  proposal_id        TEXT REFERENCES proposals(id),
  created_at         BIGINT NOT NULL,
  updated_at         BIGINT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_idea_drafts_active_title
  ON idea_drafts(round_id, norm_title) WHERE status != 'withdrawn';

CREATE TABLE IF NOT EXISTS delivery_checkins (
  id            TEXT PRIMARY KEY,
  pool_id       TEXT NOT NULL REFERENCES nodes(id),
  proposal_id   TEXT NOT NULL REFERENCES proposals(id),
  kind          TEXT NOT NULL,                 -- bought | used | impact
  status        TEXT NOT NULL DEFAULT 'open',  -- open | closed
  created_by    TEXT REFERENCES members(id),
  created_at    BIGINT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_delivery_checkins_open_prop_kind
  ON delivery_checkins(proposal_id, kind) WHERE status = 'open';

CREATE TABLE IF NOT EXISTS checkin_replies (
  id            TEXT PRIMARY KEY,
  checkin_id    TEXT NOT NULL REFERENCES delivery_checkins(id),
  node_id       TEXT NOT NULL REFERENCES nodes(id),
  member_id     TEXT NOT NULL REFERENCES members(id),
  answer        TEXT NOT NULL,                 -- yes | no
  note          TEXT NOT NULL DEFAULT '',
  created_at    BIGINT NOT NULL,
  updated_at    BIGINT NOT NULL,
  UNIQUE(checkin_id, node_id)
);
"""


# Columns added after a database was first created. Each is tried once per connect and ignored if present
# (neither engine has a portable ADD COLUMN IF NOT EXISTS that SQLite also accepts).
MIGRATIONS = [
    "ALTER TABLE members ADD COLUMN wa_phone TEXT UNIQUE",
    "ALTER TABLE members ADD COLUMN wa_opt_in_at BIGINT",
    "ALTER TABLE members ADD COLUMN wa_last_in_at BIGINT",
    "ALTER TABLE nodes ADD COLUMN charter_at BIGINT",
    "ALTER TABLE nodes ADD COLUMN pool_vote TEXT NOT NULL DEFAULT 'members'",
    "ALTER TABLE nodes ADD COLUMN match_pct BIGINT NOT NULL DEFAULT 0",
    "ALTER TABLE nodes ADD COLUMN cosign_min BIGINT NOT NULL DEFAULT 0",
    "ALTER TABLE contributions ADD COLUMN to_round_id TEXT REFERENCES rounds(id)",
    "ALTER TABLE decisions ADD COLUMN detail TEXT",
    "ALTER TABLE applications ADD COLUMN challenge TEXT",
    "ALTER TABLE nodes ADD COLUMN pool_ratify TEXT NOT NULL DEFAULT 'every'",
    "ALTER TABLE proposals ADD COLUMN payee_upi TEXT",
    "ALTER TABLE proposals ADD COLUMN payee_name TEXT",
    "ALTER TABLE applications ADD COLUMN address TEXT",
    "ALTER TABLE applications ADD COLUMN place_id TEXT",
    "ALTER TABLE nodes ADD COLUMN place_id TEXT",
    "ALTER TABLE applications ADD COLUMN registrations TEXT",
    "ALTER TABLE applications ADD COLUMN owner_tags TEXT",
    "ALTER TABLE applications ADD COLUMN age_band TEXT",
    "ALTER TABLE proposals ADD COLUMN scheme_json TEXT",
    "ALTER TABLE applications ADD COLUMN pin TEXT",
    "ALTER TABLE idea_drafts ADD COLUMN norm_title TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE idea_drafts ADD COLUMN input_summary_ids TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE idea_drafts ADD COLUMN lead_consent_hash TEXT",
    "DROP INDEX IF EXISTS idx_idea_drafts_round_norm",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_idea_drafts_active_title ON idea_drafts(round_id, norm_title) WHERE status != 'withdrawn'",
    "ALTER TABLE rounds ADD COLUMN ballot_kind TEXT NOT NULL DEFAULT 'points'",
    """CREATE TABLE IF NOT EXISTS delivery_checkins (
      id            TEXT PRIMARY KEY,
      pool_id       TEXT NOT NULL REFERENCES nodes(id),
      proposal_id   TEXT NOT NULL REFERENCES proposals(id),
      kind          TEXT NOT NULL,
      status        TEXT NOT NULL DEFAULT 'open',
      created_by    TEXT REFERENCES members(id),
      created_at    BIGINT NOT NULL
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_delivery_checkins_open_prop_kind ON delivery_checkins(proposal_id, kind) WHERE status = 'open'",
    """CREATE TABLE IF NOT EXISTS checkin_replies (
      id            TEXT PRIMARY KEY,
      checkin_id    TEXT NOT NULL REFERENCES delivery_checkins(id),
      node_id       TEXT NOT NULL REFERENCES nodes(id),
      member_id     TEXT NOT NULL REFERENCES members(id),
      answer        TEXT NOT NULL,
      note          TEXT NOT NULL DEFAULT '',
      created_at    BIGINT NOT NULL,
      updated_at    BIGINT NOT NULL,
      UNIQUE(checkin_id, node_id)
    )""",
    "ALTER TABLE members ADD COLUMN sessions_from BIGINT",      # browser sessions made before this moment no longer count (core.sign_in_by_phone)
    "ALTER TABLE ai_calls ADD COLUMN served_model TEXT",
    "ALTER TABLE ai_calls ADD COLUMN fallback BIGINT",
]


def migrate(con) -> None:
    for stmt in MIGRATIONS:
        try:
            con.execute(stmt)
        except Exception:
            pass


def now() -> int:
    return int(time.time())


def new_id(prefix: str = "") -> str:
    return f"{prefix}{uuid.uuid4().hex[:12]}"


class _Row(dict):
    """A row addressable by column name or position, like sqlite3.Row."""
    __slots__ = ("_vals",)

    def __init__(self, names, vals):
        super().__init__(zip(names, vals))
        self._vals = tuple(vals)

    def __getitem__(self, k):
        return self._vals[k] if isinstance(k, int) else dict.__getitem__(self, k)


def _connection_lost(e: Exception) -> bool:
    """A dropped server connection (not a SQL error): psycopg's OperationalError/InterfaceError with the server
    gone, or a cursor on a closed connection."""
    try:
        import psycopg
    except ImportError:
        return False
    if isinstance(e, psycopg.InterfaceError):
        return True
    if isinstance(e, psycopg.OperationalError):
        msg = str(e).lower()
        return any(k in msg for k in ("closed the connection", "connection unexpectedly", "consuming input failed",
                                      "terminating connection", "connection is closed", "could not receive", "ssl syscall",
                                      "no connection to the server", "connection reset", "broken pipe", "eof detected"))
    return False


class _PgConn:
    """Minimal shim so core/web/bot code written against sqlite3 (`?` placeholders, con.execute(...).fetchone())
    runs unchanged on Postgres. One connection, autocommit; tx() opens an explicit transaction."""

    def __init__(self, url: str):
        self._url = url
        self._in_tx = False
        self.lock = threading.RLock()
        self._pg = self._open()

    def _open(self):
        import psycopg
        # Cloud SQL (and the NAT in front of it) drops idle connections; keepalives hold them, and execute()
        # reconnects once if one is dropped anyway.
        return psycopg.connect(self._url, autocommit=True, keepalives=1, keepalives_idle=60,
                               keepalives_interval=10, keepalives_count=3)

    def _reconnect(self) -> None:
        try:
            self._pg.close()
        except Exception:
            pass
        self._pg = self._open()
        self._in_tx = False

    @staticmethod
    def _q(sql: str) -> str:
        # a literal % (a LIKE pattern) must be doubled, or the driver reads it as a placeholder and refuses the query
        return sql.replace("%", "%%").replace("?", "%s").replace("INSERT OR IGNORE INTO", "INSERT INTO")

    def execute(self, sql: str, params: tuple = ()):
        with self.lock:
            cur = self._pg.cursor()
            q = self._q(sql)
            if sql.lstrip().upper().startswith("INSERT OR IGNORE"):
                q += " ON CONFLICT DO NOTHING"
            if q.strip().upper() == "BEGIN IMMEDIATE":
                q = "BEGIN"
            head = q.strip().upper()
            try:
                cur.execute(q, params)
            except Exception as e:
                if not _connection_lost(e):
                    raise
                was_in_tx = self._in_tx
                self._reconnect()
                if was_in_tx and head not in ("ROLLBACK", "BEGIN"):
                    raise   # the transaction's earlier statements are gone; the caller's tx() rolls back and fails
                cur = self._pg.cursor()
                cur.execute(q, params)
            if head == "BEGIN":
                self._in_tx = True
            elif head in ("COMMIT", "ROLLBACK"):
                self._in_tx = False
            return _PgCursor(cur)

    def executescript(self, script: str) -> None:
        clean = re.sub(r"--[^\n]*", "", script)
        with self.lock:
            for stmt in clean.split(";"):
                st = stmt.strip()
                if st and not st.upper().startswith("PRAGMA"):
                    self._pg.execute(st)

    def close(self) -> None:
        with self.lock:
            self._pg.close()


class _PgCursor:
    def __init__(self, cur):
        self._c = cur
        self._names = [d.name for d in cur.description] if cur.description else []
        self.rowcount = getattr(cur, "rowcount", -1)      # how many rows a write touched, as sqlite3's cursor gives it

    def fetchone(self):
        r = self._c.fetchone()
        return _Row(self._names, r) if r is not None else None

    def fetchall(self):
        return [_Row(self._names, r) for r in self._c.fetchall()]


class _LockedConn:
    """A SQLite connection one thread at a time. Every transport holds one module-level connection, and a few things
    run beside the request (the round announcements, the twin's drafting); two threads inside sqlite3 at once end in
    'bad parameter or other API misuse'. The lock is re-entrant so `tx()` can hold it across a whole transaction."""

    def __init__(self, con):
        import threading
        self._con = con
        self.lock = threading.RLock()

    def execute(self, sql, params=()):
        with self.lock:
            return self._con.execute(sql, params)

    def executescript(self, script):
        with self.lock:
            return self._con.executescript(script)

    def commit(self):
        with self.lock:
            return self._con.commit()

    def close(self):
        with self.lock:
            return self._con.close()

    def __getattr__(self, name):
        return getattr(self._con, name)


log = logging.getLogger("publicbank.db")


# ----------------------------------------------------------------------------
# the working views: everything the optimizer, the twin, audit and analysis read, with no person in it
# ----------------------------------------------------------------------------
# Three layers. The tables hold everything, including an owner's name, number and address. These views hold what a
# business said and did, in full (the transcripts too: the possibilities nobody listed are in the asides), under the
# business's name, and nothing that identifies a person: no member id, name, phone, address, pin, payment id or token.
# What is published goes one step further (codes for business names, no quotes from a NO QUOTES business) and is made
# from these. A column is added here only if it would be safe on the public board or is the business's own words.
# On Postgres a login named PB_READER (default pb_reader), if it exists, is granted SELECT on the views and nothing else.
VIEWS = {
    "work_businesses": """
        SELECT n.id AS business, n.name, n.parent_id AS pool, n.place_id, a.about, a.challenge, a.team_size, a.need, a.share,
               a.contribute, a.registrations, a.age_band, a.consent AS research_consent, a.status AS registration, n.created_at
        FROM nodes n LEFT JOIN applications a ON a.node_id = n.id WHERE n.parent_id IS NOT NULL""",
    "work_needs": "SELECT id, node_id AS business, text, status, created_at FROM needs",
    "work_proposals": """
        SELECT p.id, p.round_id, r.node_id AS pool, p.title, p.text, p.min_paise, p.ideal_paise, p.source, p.cosign_nodes AS backers,
               p.scheme_json, p.status, p.created_at
        FROM proposals p JOIN rounds r ON r.id = p.round_id""",
    "work_turns": """
        SELECT t.id, i.pool_id AS pool, i.node_id AS business, t.interview_id, t.n, t.role, t.text, t.via, t.created_at
        FROM interview_turns t JOIN interviews i ON i.id = t.interview_id WHERE i.rehearsal = 0""",
    "work_readings": """
        SELECT id AS interview_id, pool_id AS pool, node_id AS business, status, sliders_before, reading_first, reading, confirmed,
               salience, revisions, created_at, updated_at
        FROM interviews WHERE rehearsal = 0""",
    "work_answers": """
        SELECT a.id, q.pool_id AS pool, a.node_id AS business, q.key, q.kind, q.text AS question, q.proposal_id, a.text, a.via, a.created_at
        FROM intake_answers a JOIN intake_questions q ON q.id = a.question_id""",
    "work_values": "SELECT node_id AS business, phase, vector, created_at FROM value_vectors",
    "work_alarms": "SELECT id, pool_id AS pool, node_id AS business, text, via, status, created_at FROM alarms",
    "work_no_quotes": "SELECT node_id AS business, created_at FROM no_quotes",
}
READER = os.environ.get("PB_READER", "pb_reader")


def make_views(con) -> None:
    """Create the working views, and on Postgres let the read-only login see them. Never raises: the service must start
    even if a view cannot be made."""
    pg = isinstance(con, _PgConn)
    for name, sql in VIEWS.items():
        try:
            if pg:
                con.execute(f"CREATE OR REPLACE VIEW {name} AS {sql}")      # keeps the grants a DROP would lose
            else:
                con.execute(f"DROP VIEW IF EXISTS {name}")
                con.execute(f"CREATE VIEW {name} AS {sql}")
        except Exception:
            log.exception("db: could not make the view %s", name)
    if pg and re.fullmatch(r"[a-z_][a-z0-9_]*", READER):
        try:
            if con.execute("SELECT 1 FROM pg_roles WHERE rolname=?", (READER,)).fetchone():
                for name in VIEWS:
                    con.execute(f"GRANT SELECT ON {name} TO {READER}")
        except Exception:
            log.exception("db: could not grant the views to %s", READER)


def work_export(con, pool_id: str) -> dict:
    """The working views for one pool, as rows: what whoever runs it may download and hand to an analyst."""
    biz = [b["business"] for b in rows(con.execute("SELECT business FROM work_businesses WHERE pool=?", (pool_id,)).fetchall())]
    out = {}
    for name in VIEWS:
        if " AS pool" in VIEWS[name]:
            out[name] = rows(con.execute(f"SELECT * FROM {name} WHERE pool=?", (pool_id,)).fetchall())
        else:
            out[name] = [r for r in rows(con.execute(f"SELECT * FROM {name}").fetchall()) if r.get("business") in biz]
    return out


def connect(path: str | None = None):
    """SQLite file (default, tests, local dev) or Postgres when DATABASE_URL is set (production)."""
    url = path if (path and path.startswith(("postgres://", "postgresql://"))) else os.environ.get("DATABASE_URL")
    if url and (path is None or path == url):
        con = _PgConn(url)
        con.executescript(SCHEMA)
        migrate(con)
        make_views(con)
        return con
    raw = sqlite3.connect(path or DB_PATH, isolation_level=None, check_same_thread=False)
    raw.row_factory = sqlite3.Row
    con = _LockedConn(raw)
    con.executescript(SCHEMA)
    migrate(con)
    make_views(con)
    return con


@contextmanager
def tx(con) -> Iterator[Any]:
    lock = getattr(con, "lock", None)
    if lock is not None:
        lock.acquire()
    try:
        con.execute("BEGIN IMMEDIATE")
        try:
            yield con
            con.execute("COMMIT")
        except BaseException:   # SystemExit and KeyboardInterrupt too: never leave a transaction half-written
            con.execute("ROLLBACK")
            raise
    finally:
        if lock is not None:
            lock.release()


def row(r) -> dict[str, Any] | None:
    return dict(r) if r is not None else None


def rows(rs) -> list[dict[str, Any]]:
    return [dict(r) for r in rs]


def j(s: str | None, default: Any) -> Any:
    try:
        return json.loads(s) if s else default
    except json.JSONDecodeError:
        return default
