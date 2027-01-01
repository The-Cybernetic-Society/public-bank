# CLAUDE.md — Public Bank node

Read this before touching anything. It is the context a previous session built up; the code is the truth
where the two disagree.

## What this is

A treasury for a community that decides together how to spend a pot, under rules anyone can read, and
that federates: a node (residency) can belong to a parent node (village pool) by sending a fixed levy per
round. One service hosts many nodes. The long-term aim is a protocol for participatory budgeting that
recurses (residency → village → network of villages, Bhutan's GMC, future Edge Cities). Edge City Goa 2026
is the first deployment: four residency nodes (Ambhasi, Build3, Creators, CIMC) under a village pool, run
by The Cybernetic Society, not by Edge City.

Round: proposals → 100-point ballots → 4 candidate plans (Equal Shares with per-member receipts, Nash,
utilitarian, maximin) → ranking (Schulze; MES wins if nobody ranks) → approval by ≥60% of ELIGIBLE
members (abstention ≠ approval) → payout queue → a human treasurer pays via `upi://` link → export.

## Layout

- `publicbank/core.py` — every operation, transport-agnostic. All business rules live here. `PBError(code)`.
  Federation: a member acts in a pool's round through the child they belong to (`node_in_tree`,
  `require_in_tree`); `cosign_proposal` + `nodes.cosign_min` gate eligibility; `pool_vote='nodes'` means one
  ballot per child by its coordinator (`can_ballot`, `voters`); `ratification_tally`/`close_ratification` pass
  a pool only when every charter-accepted child passes at its own `ratify_pct` (per-child `decisions.detail`);
  `contribute` records a child's money into the parent's round and `spendable_budget` applies `match_pct`
  (contributions + match, capped at the pool's pot); `advance` is the coordinator's one button; `needs`/`add_need`.
- `publicbank/db.py` — schema + SQLite/Postgres shim. `DATABASE_URL` set → Postgres (prod); else SQLite.
  Money is integer paise. All ints are BIGINT (Telegram ids overflow int32). New columns go in `MIGRATIONS`
  (tried on every connect, ignored if present) as well as in `SCHEMA`.
  Every transport holds ONE module-level connection for the life of the instance; Cloud SQL drops idle ones, so
  the Postgres shim uses TCP keepalives and reconnects+retries once on a dropped connection (never mid-`tx()`,
  where it re-raises so the transaction fails whole). Before this, the bot went silent after an idle spell.
- `publicbank/cns_allocate.py` — the allocator (shared with NYU's copy in `edge-city-nyu`; keep in sync,
  don't fork its semantics). Core clamps the budget to Σideal before calling it (rollover note).
- `publicbank/web.py` — FastAPI pages: `/j/<token>` join, `/j/<token>/poster.png`, `/l/<token>` login
  from bot, `/signin` (EdgeOS third-party auth; hidden until `EDGEOS_APP_KEY`), `/me`, `/n/<node>` resident,
  `/c/<node>` coordinator (approve members, advance round → DMs everyone), `/treasury`, `/export/<node>`,
  `/b/<node>` the public live board (no identities; 15 s refresh). `/n/<pool>` shows a child member the pool
  round with lead and co-sign buttons.
  The front door: `/` lists the pools; `/apply/<pool>` is the public registration form (business, person, role,
  WhatsApp number, what/where, team size, one need, what they'd share, would they chip in, research consent). A
  submit makes the business node, an `applications` row and a `join_coord` card; the same phone again updates.
  `/c/<pool>` shows the treasurer every application with a "Send card" link (wa.me to the owner with the card
  prefilled, the manual bridge until the Meta number is live). Opening a card on the web (`/j/<join_coord>`)
  makes the opener coordinator, copies the form's need into `needs` (`core.claim_application`), shows the pool
  charter to accept (`POST /n/<node>/charter`) and a `join_team` link that joins staff at once (a plain `join`
  link still needs approval). Since 30 Oct a submit signs the applicant in at once as coordinator (`verified_by='web'`,
  `core.enter_from_application`) and walks them through `/start/<node>/values` (five TRADE-OFF sliders → `value_vectors`,
  `core.VALUE_DIMENSIONS`: earn more↔spend less, this season↔the long run, my business↔the whole lane, things↔people,
  proven↔new; 1 = left pole, 10 = right, phase before/after: the twin's objective and the outcome baseline) and `/start/<node>/done`
  (the five-rule charter with Agree and continue, team link, the table, Finish → `/start/<node>/finished`, a
  confetti page). Verification is post-hoc: `/c/<pool>` shows new/joined/verified with a Verify button.
  Pages share one look (`CSS`, `FONTS`: Newsreader, Silkscreen, Plex Mono; motion off under reduced-motion).
- `publicbank/convo.py` — pure helpers both chat transports share: rupee/points parsers, rule names, error
  texts, the ballot prompt, receipts. Add shared wording here, not in a bot.
- `publicbank/whatsapp.py` — WhatsApp (Meta Cloud API) for nodes whose members live on WhatsApp (the Goan
  business federation). Identity = the phone number WhatsApp verified (`verified_by='whatsapp'`). `JOIN <code>`
  from an owner's card (`join_coord` token → coordinator, shown the parent's charter, `nodes.charter_at`) or a
  forwarded team link (`join` token → active member at once); `JOIN` alone registers a new node under
  `PB_WA_POOL`. Round as keyword conversations (STATUS/PROPOSE/VOTE/RANK/APPROVE/LINK/PAYOUTS/CANCEL), state in
  `wa_state`, buttons and list messages carry what Telegram callbacks would. `sender` is swappable (tests).
  Free replies only inside the 24h window; otherwise the `PB_WA_TEMPLATE` template. Webhook `/wa` in main.py
  (GET handshake, POST signed with `PB_WA_APP_SECRET`), de-duplicated by message id via `idempotency`.
- `publicbank/auth.py` + `publicbank/app_api.py` — sign-in with a WhatsApp code and the JSON API behind cyberneticsociety.com/app
  (5 Nov). Who may sign in = the canonical list: `members.wa_phone` and the numbers businesses registered with on the form
  (`core.phone_registered`, `core.member_for_phone`). `POST /auth/wa/start {phone, cc}` mints a six-digit code (`auth.start`:
  stored as an HMAC with `PB_SECRET`, ten minutes, three codes per number per hour; an unknown number gets the same quiet
  `{ok, via:"none"}` so the endpoint never says which numbers are ours) and `whatsapp.send_otp` delivers it: the
  authentication template `PB_WA_OTP_TEMPLATE` (body + copy-code button), else plain text inside the 24h window, else the
  `PB_WA_TEMPLATE` text; with no `PB_WA_TOKEN` the code is only logged (`via:"log"`, local dev). `POST /auth/wa/verify` (five
  guesses) → `core.sign_in_by_phone`: the web member who registered the business gains `wa_phone`; a number whose card was
  never opened becomes a `whatsapp` member seated as that business's coordinator (`claim_application`). It answers a bearer
  token (`auth.mint`, itsdangerous, ninety days) that the static site keeps in localStorage and sends as `Authorization:
  Bearer`; `web._member` reads it before the cookie, so every signed-in page accepts it too. `GET /me/home.json` is the whole
  picture for one business (member, business with needs/values/verified/charter, pool, round with stage words, fund, timeline,
  the five axes, the map's businesses, every proposal in `twin.rank_for` order with tags on all five axes, backers and lead BY
  BUSINESS NAME, my ballot, plans + receipt + my ranking, decision, ledger, the twin's questions, the business twin's scheme
  slots); `POST /me/{propose,lead,cosign,ballot,rank,approve,need,values,charter,twin/answer}` each make one core call and answer
  the refreshed home (+`result`); `POST /me/twin/ask` answers a question (`twin.ask`: the model with the home as context when
  `ANTHROPIC_API_KEY` is set, else `_plain_answer` from the same facts). `twin.questions_for` is the twin asking: charter →
  sliders → a need → "would you use <best draft>?" (yes co-signs, no is kept in `twin_answers`) → the after-round sliders →
  what a leftover should go to. CORS only for `PB_APP_ORIGINS` (the site, localhost:8031), via a middleware on `/auth/`,`/me/`.
  Names of businesses are public already (the board, the map); who backs what, who leads, your ballot and receipt are only
  here, behind the sign-in. WhatsApp: `LOGIN` replies with a sign-in link. `tests/test_app.py`.
  Later on 5 Nov: `POST /me/profile {display, business, place}` (the business's name and place only for its coordinator; the place
  through `places.resolve`, else `unknown_place`), the home carries `choices` (`_choices`: backed, led, proposed, ballot, ranking,
  verdict, every `twin_answers` row with its proposal's title) and `business.values_after`, and the CORS middleware also lets the
  site's origins read `/twin/map.json` and `/twin/<id>/card.json` (no `no-store` on those) for the app's tappable map of Goa.
- `publicbank/app/` — the signed-in Commons page (21 Nov: moved here from the cyberneticsociety.com repo so page and data share one
  origin). `index.html`, `app.js`, `app.css`, and `site.css` (a COPY of the brochure's stylesheet; refresh it when the look there
  changes). Served by web.py: `/app/` (no-cache), `/app/assets/<name>` (css/js only), `/app` → 301. The script calls this origin
  (`BASE=''`; `?api=<origin>` still overrides for a split setup). It signs in by bearer token (the code flow) or by the session cookie:
  on load with no token it asks `/me/home.json` once, so a browser that arrived through a tapped link is already in. `/l/<token>`
  (kind `login`) now lands on `/app/` by default and its GET page submits itself after 150 ms (a preview crawler runs no script, so
  the token is not spent by the preview); `POST /me/signout` drops the cookie. The brochure's "Sign in" links point at `/app/` here.
- `publicbank/templates.py` — the WhatsApp templates (11 Nov): every message the number may START a conversation with, outside a
  shop's 24-hour window: `TEMPLATES` (name, category, when, body with {{n}}, examples, up to three buttons: `quick` with a payload the
  webhook gets back, `url` = `/l/{{1}}` with a one-time sign-in token so the page opens signed in, `copy` for the code), `REPLIES`
  (the free text the twin says after a tap), `check` (Meta's rules of form), `meta_payload` (POST /{WABA}/message_templates),
  `send_components`, `preview_html` (`/wa/templates` on the service, noindex; also published as an artifact for review).
  UTILITY only, plus the AUTHENTICATION code; no MARKETING. `whatsapp.send_template(phone, name, params, payloads)` mints the token
  and sends; a tap arrives as a `button` message whose payload goes through `on_button`: `use:<pid>:y|n` (yes co-signs for the
  member's business, both are kept in `twin_answers`), `q:<key>:y|n`, `cmd:swap` (opens a free reply kept as a `swap` answer),
  `cmd:ask` (a question for `twin.ask` with the app's context), `cmd:done|later`; STOP clears `wa_opt_in_at` so `send()` goes
  quiet, START restores it. `tests/test_templates.py`. Not yet built: the schedule that sends them (draft ready, one short, freeze,
  ballot, approve, result, paid, weekly) and the Management API call that registers them; both wait on the Meta number.
- `publicbank/intake.py` + `publicbank/stt.py` + `publicbank/wa_twilio.py` — the Commons asking and the businesses answering (17 Dec).
  `intake.py`: three kinds of question in `intake_questions` (`intake` = the first interview, `SCRIPT`, five concrete questions made per
  pool by `ensure_script`; `group` = `ask`, one question to every business; `proposal` = `pressure_test`, what would make this proposal
  fail for you), one answer per business per question in `intake_answers` (`record`; a later answer replaces; `withdraw` by the business
  or the treasurer). `digest(pool, named)` is the visibility rule in one place: `named=True` (a member of a VERIFIED business, or the
  pool's treasurer/coordinator: `can_see_names`) gives every answer under the BUSINESS name, never a person or a number; `named=False`
  (anyone) gives verified businesses' answers only, no business attached, in hash order, with business names, people's names, numbers,
  emails and links cut by `redact`, and NO words for a question with fewer than `PB_INTAKE_PUBLIC_MIN` (3) answers. Redaction is by
  pattern and cannot catch a self-description; the privacy page says so. Endpoints: `GET /me/voices.json` (named, plus `mine`; 403
  `not_verified` still answers `mine`) and `GET /commons/<pool>/voices.json` (public feed, any origin). No page shows them yet.
  WhatsApp (whatsapp.py): `QUESTIONS` runs the interview one question at a time (state `iq`, then `iq_end` so REDO still works; SKIP
  passes; while `iq` is open a multi-word message is always an answer, even one that opens with "need" or "stop"); the `one_thing`
  answer becomes the business's need when it has none (→ `twin.schedule`). `ASKALL <text>` and `PRESSURE` (list → `pt:<proposal>`) are
  for the pool's treasurer or coordinator; `put_question` sends to every business's coordinators: inside the 24h window with nothing
  open the question itself and state `iq`, otherwise one line with no line breaks (it may travel as a template parameter) saying
  Reply QUESTIONS. A voice note (`on_audio`) is taken only when a free-text question is open (`VOICE_STATES`): `sender.media` fetches
  it, `stt.transcribe` posts it to `PB_STT_URL` (OpenAI transcription shape; `transcriber` is swappable; no service → "please type"),
  the transcript goes through `on_reply(via="voice")`, which skips keyword dispatch and echoes "I heard: …, reply REDO". The audio is
  never stored. `wa_twilio.py`: `PB_WA_PROVIDER=twilio` swaps `whatsapp.sender` for `TwilioSender` (Messages.json; `PB_TW_*`), webhook
  `POST /wa/twilio` in main.py (form; answers empty TwiML because any other body is sent to the person). The Twilio account is
  SHARED with other work, so the account's auth token (it opens everything and cannot be scoped) is NOT on this service: the API
  is called with a Restricted API key (`PB_TW_API_KEY_SID`/`_SECRET`, `wa_twilio.api_auth`), and a request is known to be Twilio's by
  `PB_TW_WEBHOOK_SECRET`, which Twilio sends as HTTP Basic because its webhook URL is `https://twilio:<secret>@host/wa/twilio` (the
  first, unauthenticated try is answered 401 + `WWW-Authenticate`). `X-Twilio-Signature` (base64 HMAC-SHA1 over the exact URL + sorted
  fields) is checked as well only if `PB_TW_AUTH_TOKEN` is ever set; with neither configured every request is refused. Twilio has no free-form buttons,
  so `buttons`/`list` go as numbered text and the ids wait in `wa_choices`; `handle_twilio` turns "2" back into the id (used once;
  any later plain text from us forgets the list, so a number typed as an amount is never read as a choice). Templates are content
  SIDs from `PB_TW_CONTENT` with variables numbered body-first then the link; quick-reply payloads live in the content template, so
  `templates.py`'s per-message payloads do not apply there. Voice notes are fetched only from Twilio hosts (the credentials go with
  the request) and deleted from the account after (`PB_TW_KEEP_MEDIA=1` keeps them). `tests/test_intake.py`.
  First contact (`whatsapp.recognise`, 17 Dec): a number no member holds yet but a business registered with on the form is signed in as
  that business's coordinator when it first writes (`core.sign_in_by_phone`; WhatsApp delivering the message proves the number, the same
  proof a sign-in code gives), so an owner who never opened a card can just send QUESTIONS. A number in `PB_WA_TREASURERS` is seated as
  treasurer of `PB_WA_POOL` (else the home pool) on contact: how the person running the Commons gets ASKALL and PRESSURE on WhatsApp.
  Around the conversation (20 Dec). The closing line gives `interview.progress` (N of M businesses, counts only; `PB_TALK_GOAL` adds
  when the vote opens). No points, streaks, leaderboards or "did you know" lines: they bend the answers being measured. The fund is the study, so every business is in `interview.dataset`; `NO QUOTES` / `QUOTES` (table `no_quotes`) marks one whose
  words are never quoted and whose row is not passed on (`quotable: False`). `FLAG <words>` (table `alarms`; state `al_text`, voice too): any business says
  something is wrong, and it goes to `PB_WA_AUDITORS` and the pool's coordinators directly. This is the audit part's alarm line; the
  five-part design (businesses, optimizer, twin, public works, audit) is in the pilot doc.
  HOW WE SPEAK TO BUSINESSES (20 Dec; a rule for every message a business can receive, fixed or written by a model). Many owners
  do not have English as a first language, and they owe us nothing. So: short sentences, one idea each. Common words; no idioms
  ("has its say", "spoken for", "back it"), no internal words (node, round, pool, vector, twin, ballot where "vote"
  will do; "idea" not "proposal"). Digits for numbers. Say what to do next in plain words ("Reply TALK to start"). When something
  fails it is our fault: say sorry, never count their mistakes or tell them their message was too long. Do not repeat the privacy
  policy or anything they already agreed to. Do not explain our aims or methods. Warm, never clever. Since 1 Jan, a little more like a person talking: "Hi" not "Hello", "Thanks", and the common short forms
  (I'm, I've, I'll, it's, don't, isn't, here's) where they read naturally; no slang, and not in every sentence. The three main
  questions of the conversation and the lines approved for their content (the grant and free answers, the languages line, the line
  about other businesses) keep their words. Any prompt that has a model
  write to an owner must carry the same instruction. `TRY AS <business name>` (treasurer) shows exactly what that owner would see.
  The first message (1 Jan; `invite.py`, WhatsApp `INVITE`, treasurer or coordinator). One approved line to every business, inside the
  notice template (`PB_WA_TEMPLATE`), asking it to reply TALK. The line is `invite.FIRST_MESSAGE` and nowhere else; `invite.WRAP` repeats
  what the template puts around it, only so the preview can show the whole message (keep it in step with the registered template).
  `INVITE` previews (who, who is left out and why, the exact words, a code) and sends nothing; `INVITE VERIFIED` and `INVITE ONLY a, b`
  narrow it; `INVITE TEST` goes to the sender's own number; `INVITE SEND <code>` sends, and refuses if the wording or the list changed
  since the preview or while `PB_TALK` is off. Each business is claimed in `invite_log` before its message is handed over, so nobody
  is messaged twice; a refusal is `failed` (tried again by the next send), a timeout or 5xx is `unknown` (never sent again by itself:
  `INVITE RESOLVE <name> SENT|RETRY` after a look at the provider's log). `sent` means the provider accepted it, not that a phone
  showed it: delivery receipts are not wired. A business that said STOP, has no number, or has had its conversation is left out.
  Unverified businesses ARE included. After the first message any answer with nothing else open (ok, yes, hi, a sentence) starts
  the conversation instead of the menu (`whatsapp._invited`). `INVITE STATUS`: sent, wrote back, started, finished, by business name.
  `tests/test_invite.py`. The Postgres cursor now carries `rowcount` (the claim needs it).
  With it (1 Jan, from a test of what owners really type): STOP is matched on the whole message without punctuation ("Stop.",
  "please stop", "unsubscribe") in every state; `touch` opts a number in on its FIRST message only, so a "thanks" after STOP no
  longer opts it back in (START does); `send` and `put_question` skip a number that said STOP (`whatsapp.opted_out`). A greeting,
  photo or sticker mid-conversation gets the open question again, not the menu (`_reask`). A bare "no" at the recap asks what to
  change instead of closing the conversation. A one- or two-letter need on the form no longer breaks the owner's first message
  (`core.claim_application`). An error while handling a message answers "Sorry, something went wrong on our side".
  The conversation (20 Dec; `rehearse.py`, WhatsApp `TALK`, on for businesses only with `PB_TALK=1`). Three moves: the business's
  profile from its registration form shown back and corrected, two open questions, then yes or no with a reason on up to three
  proposals it does not already back, then a recap whose only rupee figures are a receipt of its share. Probes ask "Would your
  business use this? YES or NO, and why"; rupees are never in the question. Every turn is kept in full in `interview_turns`; the
  running state is in `interviews.reading` so `TALK` picks up where it stopped; the finished record (JSON, `kind: three_moves`) is
  in `interviews.confirmed`; `interview.dataset` is the study's view. Since 1 Jan every owner is also asked `rehearse.IDEA_ASK` ("The fund can
  pay for one thing that you and other businesses share. What should it be?") as question 3 of 3, BEFORE any idea from another business
  is shown (only the first to answer used to be asked): an answer given after seeing others' ideas is shaped by them. The record keeps
  `idea` and `idea_when` ("before_ideas"; "after_ideas" for an owner who was already being shown ideas when this came in and was asked
  after them; null for one already at the recap, who is not asked). Also since 1 Jan the first two questions start from what the owner
  told us when registering, shown back in its own words (`rehearse.need_question`, `share_question`; clipped at a word past 160
  characters): "You told us you need: … How do you manage without it today?" and "You said you could share equipment and space. What exactly, and when is it free?" (the form
  asked this as tick boxes, so what is on file is a kind of thing, not a thing), with a plain question for a blank (`NEED_BLANK`, `SHARE_BLANK`). The general first question
  (`OPEN_1`) is gone. The three main questions are fixed, word for word; after each answer the model may ask a follow-up
  (`rehearse._follow`, `FOLLOW_SYSTEM`). It is told what the fund is looking for (`PURPOSE`: swaps, lending, a shared person, training,
  buying together) and what is worth knowing (what the business has and when it is free, what it wants, what it pays outsiders for, the
  chore that eats time), and it gets specific: "labour" → what kind of work → the skill → hours and when; roles and skills, never staff
  names. It never suggests an idea and never names another business. It may answer an owner's question in one or two short sentences from `rehearse.FACTS` only: a list of plain lines, each with the public page or document it was taken from beside it (the front page, the privacy page, the status document, the approved template). Add a fact only with its source; a thing not decided is answered "That is not decided yet.", a thing not covered "I do not know that. Reply FLAG and a person will answer."
  A message that belongs to an earlier question is filed there ("Thank you. I added that.") and the open question asked again, once.
  Follow-ups have a cost: `BUDGET` = 10 points a conversation; the model prices each question 1 (yes/no), 2 (a fact known at once),
  3 (think or estimate), 4 (look up) and this code counts the points and refuses a question the budget cannot pay for; also at most 3 in
  a row at need and share and 1 at idea (`MAX_IN_A_ROW`). The owner never sees points. "skip", "next", "no" and the like move on.
  With the model down the three questions still run. Every answer is kept in `record.answers` ({q, kind main|follow_up|late, asked, said};
  a follow-up also keeps cost, want, changes, reply_seconds, reply_words, skipped, for fitting the costs to real owners later), and
  `record.follow_up_points`. When the idea question is answered, before any other idea is shown, the model writes `record.learned`
  (`_learned`: haves, wants, pays_outsiders_for, chores, customers, tried, own_idea, open_questions, each item naming the answers it came
  from); it can be made again from the answers. The recap groups what was said under need, share and idea. The loop that goes back to a
  business with a new question, and the matching of swaps, are NOT built; `learned.open_questions` and `answers` are what they would start from.
  The model for every step of the owner conversation (follow-ups, what was learned, reading a correction, choosing ideas) is
  `interview.TURN_MODEL` = `claude-opus-5-6` since 1 Jan, chosen by the person who runs the fund after a test on made-up groups of
  businesses in which it found more than `claude-fable-5-2` at the same number of questions; `PB_TALK_MODEL` overrides it. Effort is
  low, no thinking setting is sent (this model always thinks), no tool choice is forced, a refusal falls back server-side and, if that
  declines too, the conversation goes on without. Thinking counts against max_tokens, so every call gets at least `interview.ROOM` (4000).
  A follow-up and the learned note keep which model wrote them and whether it was a fallback (`asked_by`, `learned.by`; null when the
  provider did not say). `aicost.PRICES` has its price (4 / 20 dollars a million); an unknown model is costed at the dearest known.
  This model needs the API account to keep data 30 days; an account set to keep nothing is refused, and the conversation then runs
  with no follow-ups, so look at `ai_calls` after the first real conversation. Reply time on WhatsApp has not been measured.
  What owners are told about other businesses (1 Jan; `rehearse.PROMISE`, the last line of the first message): "I may tell other
  businesses what you need or can share, without your name." Finding a swap means asking a second
  business a question it can answer, so the need or the thing is passed on, never the name. Owners are NOT told they can have something
  kept private, and no message promises it: a model reads the answers, and what a model keeps back cannot be promised. Behind the
  scenes an owner who asks anyway (the model's reading, `private`: this | earlier | all; plain words when the model is down,
  `_PRIVATE`) is answered only "Okay. I have noted that."; the answer is marked `private` in `record.answers` (or `record.private_all`),
  left out of `share_answer`/`twin_answers`, and every `learned` item that came from it is marked too. A request made while answering
  yes or no on an idea is NOT caught yet. Anything built later that passes one business's words to another must leave out what is
  marked. `tests/test_talk.py` also checks that nothing said in the conversation appears on the front page, the board, the summary,
  the map, the answers feed or another business's own page. Older and unchanged: the need from the SIGN-UP form is public under the
  business's name on the map, and an AI-written idea on the board names the business whose need it came from.
  Ideas from the board are NOT shown in the conversation since 1 Jan (`rehearse.SHOW_IDEAS`, off unless `PB_TALK_IDEAS=1`): the vote
  will show every idea, from a business or written by AI, unlabelled and for the first time, and an owner who had already said yes or
  no to some would not be voting fresh. The conversation ends after the owner's own idea and the recap; the first message
  (`whatsapp.talk_intro()`) no longer promises a look at ideas; the model is not asked to choose any; the record has `probes: []` and
  `ideas_shown: false`. The yes-or-no step and everything under it is still in the code and its tests run with the switch on.
  An owner who passes on the idea question ("skip", "nothing", "no") is asked once more in other words (`rehearse.IDEA_AGAIN`):
  every business's own idea is wanted for the vote. A second pass is taken as the answer and the record's `idea` is empty.
  Voice: each main question ends "You can send a voice note. It is faster." only when transcription is configured (`rehearse._voice`).
  A note longer than the service's thirty seconds is cut between Ogg pages into pieces of about 25 seconds, each a whole Ogg Opus file
  (`stt.split_ogg_opus`; nothing decoded, nothing stored), transcribed side by side and joined in order (`stt._long`); over
  `PB_STT_MAX_SECONDS` (600, ten minutes: about 24 pieces, six at a time, a piece that fails is tried once more) the owner is asked to send shorter notes. One answer is kept up to `rehearse.SAID_MAX` (12,000 characters; it was 2,000, which cut a voice note after about two minutes); the echo and the recap show a long answer by its start. Checked against made-up files and ffmpeg, not yet against the
  live service with a real long note. The model is also still called to read a profile correction and to pick which ideas to ask about. The record keeps `questions` (the two as asked; `OPEN_1` for a conversation begun
  before this) and `share_answer`, which is also written to `twin_answers` (kind `share`, key the business) for finding swaps. No vector is written: the five sliders stay as the owner set
  them, as background for analysis and for drafting proposals, and are never shown back as labels. `interview.py` now holds only
  the model call (`_ask`, logged and costed) and the record. The earlier conversation that read an owner against the five
  trade-offs was deleted on 20 Dec; do not bring it back. The first message does not repeat the privacy policy (study, AI, quoting):
  every business agreed to it when registering. `TRY TALK` is `TRY 16 LAST`.
  Business 16 (20 Dec; `rehearse.py`, WhatsApp `TRY 16 [FIRST|MIDDLE|LAST]`, treasurer only). A rehearsal of the conversation as now
  designed, in three moves: the profile shown back and corrected; two open questions before anything is suggested; then up to three
  proposals from the pool's real board, chosen for this business by the model and put in ONE fixed form, in rupees of the business's own
  share ("it would use about ₹N of your ₹S share. Would you put that in? YES, NO, or an amount"). The model chooses which to ask about and
  never how it is worded; nothing said is a vote. The recap shows where the share went and whether each backed proposal's backers could
  cover it between them (the Method of Equal Shares, said in rupees). FIRST has nothing to react to and asks what the business would
  propose; MIDDLE simulates half the board. Saves nothing; state lives in `wa_state` (`p16`). The design it rehearses (profile first, a
  grid of business x proposal in rupees, sliders recorded but not used for scoring, conversation and optimizer as one part checked by the
  ballot) is the live conversation too: see "The conversation" above.
  The working views (20 Dec; `db.VIEWS`, `db.make_views`, `db.work_export`). Three layers: the tables (everything, with owners' names,
  numbers and addresses); the `work_*` views (what each business said and did IN FULL, transcripts included, under the business's name,
  with no member id, person's name, phone, address, pin, payment id or token); and what is published (codes for names, no quotes from a
  NO QUOTES business), made from the views. The optimizer, twin, audit and any analysis should read the views, not the tables. Rehearsals
  are left out. `GET /c/<pool>/work.json` (coordinator or treasurer) downloads one pool's views. Views are made at every start; on
  Postgres with CREATE OR REPLACE so grants survive, and a login named `PB_READER` (default `pb_reader`), if it exists, is granted SELECT
  on them and nothing else. Not yet run on Postgres when written: `make_views` never raises, so check the log after the first deploy.
  To make the read-only login (once, from a machine signed in to the project): find the instance with `gcloud sql instances list`,
  connect as the service's own database user, and run `CREATE ROLE pb_reader LOGIN PASSWORD '...' NOSUPERUSER NOCREATEDB NOCREATEROLE;`.
  Do NOT use `gcloud sql users create`: on Cloud SQL that makes a superuser. Restart the service so it grants the views, then check as
  pb_reader that `SELECT count(*) FROM work_businesses` works and `SELECT * FROM applications` is refused. Connect through the Cloud SQL
  Auth Proxy; the password stays on that machine.
  What the AI costs (20 Dec; `aicost.py`). Every model call (interview turns and readings, proposal drafting, ASK) is written to
  `ai_calls` with its tokens and its cost in micro-dollars at the published price. `PB_AI_BUDGET_USD` (default 25 a month): past it the
  model is not called and everything falls back to what a service with no key does. `PB_ASK_PER_DAY` (default 20) caps one person's
  free-form questions. WhatsApp `COSTS` (treasurer) shows the month; `whatsapp.cost_watch` tells `PB_WA_TREASURERS` once at 80%, once at
  100%, and one line a week from Friday while anything was spent. The provider's console is the bill; this is the service's own count.
  Which model answered (1 Jan; `aicost.served`, `ai_calls.served_model`, `ai_calls.fallback`). Every call allows a server-side fallback,
  so the model asked for (`ai_calls.model`) is not always the one that wrote the reply. Each logged call now also keeps the model
  the provider says produced the message (the response's top-level `model`) and whether a fallback model ran (a `fallback_message`
  entry in `usage.iterations`): 1, 0, or NULL when the response did not say (the scripted model in tests, a call that failed before an
  answer). Rows written before this are NULL in both and cannot be filled in afterwards. Cost is still worked out from the model asked for.
  Sarvam for voice notes (19 Dec): with `PB_STT_URL=https://api.sarvam.ai/speech-to-text`, `stt._sarvam` sends the `api-subscription-key`
  header, `model` (default `saaras:v4`), `language_code` (default `unknown` = detect) and optional `mode` (`PB_STT_MODE`), and reads
  `transcript`. Chosen because it lists Konkani and code-mixed speech; its REST endpoint is for notes of about thirty seconds.
  `PB_WA_QUESTION_TEMPLATE` (17 Dec): outside the 24h window `put_question` sends a question through its own template ({{1}} business,
  {{2}} question; on Twilio a content SID under that name in `PB_TW_CONTENT`), because Meta filed the one-variable catch-all
  `PB_WA_TEMPLATE` as MARKETING. Body as submitted: "The Commons has a question for {{1}}: {{2}} Reply QUESTIONS to answer by text or voice note."
  Deploy: `ci-deploy.sh` and `deploy.sh` mount `PB_WA_PROVIDER`, `PB_WA_NUMBER`, `PB_WA_TEMPLATE`, `PB_WA_QUESTION_TEMPLATE`, `PB_WA_TREASURERS`, `PB_TW_ACCOUNT_SID`, `PB_TW_API_KEY_SID`, `PB_TW_API_KEY_SECRET`,
  `PB_TW_WEBHOOK_SECRET`, `PB_TW_AUTH_TOKEN`, `PB_TW_FROM`, `PB_TW_CONTENT`, `PB_STT_URL`, `PB_STT_KEY`, `PB_STT_MODEL`, `PB_TALK`, `PB_TALK_MODEL`, `PB_TALK_READ_MODEL`, `PB_TALK_GOAL`, `PB_WA_AUDITORS`, `PB_AI_BUDGET_USD`, `PB_AI_PRICES`, `PB_ASK_PER_DAY` from Secret Manager when a secret of that name exists.
- `publicbank/setup_businesses.py` — seed a business federation: pool + one node per business + owner cards.
- `publicbank/twin.py` — needs → draft proposals in the pool's round. Plain stem-overlap grouping by default; with
  `ANTHROPIC_API_KEY` the model (`claude-opus-5-5`, server-side fallback on refusal) groups and prices, falling back
  to the plain path. Only need texts, business names and each business's slider lean go out. Drafts have no lead and no
  signatures. One need is enough for a draft (`min_nodes=1`, written as the lane's shared version); a later need that reads
  like an existing twin draft is attached to it (`core.attach_need_to_draft`) rather than drafted again.
  `tags_for` places a text on each axis (-1..+1, left/right stem lists in `TAG_WORDS`, `_conf` says which axes it spoke to);
  `rank_for(con, node_id, proposals)` orders proposals for one business by closeness to its slider positions plus its need (`suggested` = built from or like its need). The
  onboarding table card and the WhatsApp COSIGN list show the top ten in that order.
  `twin.schedule(pool_id)` drafts in a background thread with its own connection (inline under `PB_TWIN_INLINE`); it runs
  after every charter acceptance (web and WhatsApp) and every recorded need, and from the "Draft proposals from needs"
  button on `/c/<pool>`. The onboarding page itself asks `POST /start/<node>/draft` while its need is open: Cloud Run
  gives a background thread no CPU after the response, so the request is where drafting actually happens on prod.
- Signed-in pages without the cookie (`_require`) raise `NeedSignIn`, answered as an HTML "Sign in first" page (401) that
  says to send the bot /me (Telegram) or STATUS (WhatsApp) and open the link, not a JSON blob (3 Nov). The new-business
  Telegram notice to treasurers carries a per-treasurer login link (`_notify_treasurers(..., open_path, label)`, "Verify:
  /l/<tok>?next=/c/<pool>"): Telegram's in-app browser has no cookie, so a bare /c/ link only ever showed the 401.
  `python -m publicbank.notify --resend-unverified <pool>` re-sends that notice (lead "Not yet verified on") for every
  business whose application is not `verified`, each with a fresh login link; on prod through the seed job, which must be
  given TELEGRAM_BOT_TOKEN for the run (the job's own env has only DATABASE_URL and PB_BASE_URL).
- `publicbank/decks/*.html` — presentations hosted on the site at `/deck/<slug>` (3 Nov): each file is the whole page
  (own CSS in the site's look, scroll-snap slides, arrow/space/Home/End keys, a slide counter, noindex, print one slide per
  page); the route only checks the slug is `[a-z0-9-]+` and the file exists. `/deck/assets/<name>.png|jpg|svg` serves `publicbank/decks/assets/` (board-3nov.png: the live board on 3 Nov). The three-asks deck's world map is an inline SVG built from Natural Earth 110m (public domain) by a throwaway script: equirectangular, lat 85 to −58, countries that voted on a budget in gold, twin countries in grey, dots and labels per place. `social-welfare`: the 3 Nov 2026 meeting with
  Subhash Phal Dessai (Social Welfare, Drinking Water, Disabilities, River Navigation): the Goa AI Policy 2026 (22 Oct,
  hackathon with 100 problem statements from 35 departments, IT-owned), the twin as it stands, Sanguem's card, his 66
  schemes in the catalogue, three bounded 90-day pilots, and the ask (one problem, one contact, one dataset). `three-asks`: the same meeting, built around the
  live North Goa round (₹5 lakh, 7 businesses, 6 proposals, first round 2 Dec) with a gold "For you" line on every slide,
  the blog post's governments and studies as a table and cards, and the three escalating asks on one closing slide: match ₹5 lakh for South Goa
  (Sanguem), one departmental problem on the twin in 90 days, one per cent of one scheme line voted by its beneficiaries
  under the AI Policy 2026.
  Split 3 Nov (evening): the public deck is `goa` (slides 1–6, the closing links and contact line moved onto slide 6; cyberneticsociety.com's
  "deck for Goa's ministers" button points here); the full seven-slide deck with the asks is at the unlisted slug `three-asks-ut3sjtutsbk3` (noindex, but
  not protected: anyone with the URL can open it); `/deck/three-asks` 302s to `/deck/goa` (`DECK_MOVED` in web.py).
- `publicbank/schemes.py` + `publicbank/places.py` — the digital twin of Goa's local bodies (added 2 Nov). `schemes.py` imports
  the "Goa schemes — first pass" workbook (`../../NOTES/digital-twin/Goa_schemes_first_pass.xlsx`, outside git; machine-read
  from goa.gov.in PDFs + the GIPARD handbook + the 2026-27 Demands for Grants, unverified by any department) into
  `data/goa_schemes.json` (`python -m publicbank.schemes --import <xlsx>`): one entry per scheme, amendments hung off the
  scheme they change (`core_name`/`parent_of`), `REQUIREMENTS` = regexes that tag what a scheme asks of a place (`needs`:
  st, sc, tribal_area, fishers, brackish, farmers, livestock, rural/urban, bpl, shg, coop, fra, ngo …; `bodies` = which local
  body applies; `people` = applicant classes; `scope`). Since 2 Nov the import also merges the business portals
  (`--business msme.goa.gov.in=data/sources/goa_msme_schemes.csv --business startup.goa.gov.in=…`, `merge_business`: same
  name or core name → the workbook scheme gains the portal as a source, link and blanks; else a new scheme with `tags`)
  and Goa Online (`--services data/sources/goa_online_services.csv`, `merge_services`: `cat["services"]` plus `apply_online`
  on the scheme a service applies for). 770 schemes, 212 services; data/sources/README.md says what each portal gave and
  withheld (Startup Goa was read from the Internet Archive: its certificate has expired). `places.py` builds `data/goa_divisions.json` from `data/sources/`
  (`--build`): Census 2011 PCA village rows summed per village panchayat through the LGD village→local-body mapping (189
  panchayats, 14 towns; six split villages halved), plus optional `goa_place_names.csv`, `goa_place_flags.csv` (coastal,
  estuarine) and `goa_programmes.csv` (mgnrega_job_cards, shgs, fisher_households, dairy_societies, pmayg_houses,
  weaker_panchayat) merged by LGD code or id. Talukas, districts and the state are roll-ups computed on request.
  `verdict(place, scheme)` → eligible | plausible | unlikely (+ `drawing` when programme data shows it running), with the
  reasons and the step for plausible; `judge(key, profile)` is the one place a rule meets a figure. Group requirements
  (shg/coop/ngo/fra) only constrain when nobody can apply alone (`INDIVIDUAL_CLASSES`); a body scheme's scope is which body
  applies, not its text. Pages: `/twin?level=` index, `/twin/<id>` (facts card, counts, sections body/groups/people, unlikely
  folded, budget lines), `/twin/<id>.json`. `tests/test_twin.py`. Data is static for the process (`summary_of` cache).
  `publicbank/twinmap.py` — the tappable map on the front page and `/twin`: `data/goa_map.json` (DataMeet census village
  polygons, ODbL, dissolved per body/taluka/district by `places --build-map`, shapely at build time only; three bodies have
  no shape) served at `/twin/map.json`; plain SVG + JS, three scales on one control, tap a district or taluka → card + "See
  its …" zooms in with a breadcrumb back out; state in the URL hash (`#place=…&level=…&focus=…`) so the front page's 60 s
  refresh and shared links land on the same place. The card (`/twin/<id>/card.json`, `places.card`) shows four figures, the
  counts and the three schemes worth attention first: `places.score` = impact (money on a log scale × who can act × reach
  here × how much more here than the typical body, `across_goa` rarity/avg_reach cached per process) × ease (eligible 1,
  plausible 0.55 − 0.1/step, unlikely or already running 0); `top_schemes` dedupes near-identical titles, and the card shows
  `top_by_audience`: one scheme per slot (the body itself, groups and societies, households and people), so a place reads as a
  portrait rather than the same big-money body grant everywhere.
  Since 2 Nov the registration form asks where the shop is: `applications.address` (as typed; stays on `/c/<pool>` and in its
  CSV, never public) and `applications.place_id` → `nodes.place_id` (the local body, `places.resolve`: a typed name, "Name ·
  Taluka", a village or an alias; else the server reads a place name off the address). The form offers a typeahead over
  `places.choices()` (539 labels: bodies, census villages, aliases, inline as a datalist), a "Looks like X — use it" suggestion
  from the address, and "Use my location" → `GET /twin/locate?lat&lon` (`places.locate`, ray casting over the map polygons; the
  point is not stored). `GET /twin/businesses.json` lists the home pool's VERIFIED businesses with their place (`core.verified_
  businesses`); the map draws a count marker per place (`c`, each feature's representative point) and the card lists the names.
  WhatsApp self-registration (`JOIN` with no code) and the seeds do not set a place yet.
  Front page order (2 Nov): intro, fund bar + Register, Who's in as seals (`_seals`), `commonsmap.map_section` (dots and the
  most-backed proposal's connections, no controls; the map script ships with it), Funding proposals, `commonsmap.twin_section`
  (two paragraphs: the twin, and the AI drafting from it, ending in a Learn more link to /notes/what-is-a-digital-twin, a
  2 Nov post for an official reader: real city twins (Singapore, Helsinki, Herrenberg, Hamburg, Varanasi, Ahmedabad),
  participatory budgets (Porto Alegre, Kerala, Pune, Paris, NYC, Scotland), the outcome studies (Gonçalves 2014,
  Touchton & Wampler 2014, Johnson et al. 2023) with sources; the slider demo and the simulation paragraph were cut),
  then a Propose your own button to /apply/<pool>?propose=1 (the form opens with a gold note, `PROPOSE_NOTE`: register first, the
  proposal form is on the page after; nothing else is threaded through, the table card after registration already carries
  the propose form on top), How it works, Timeline, blog, record. The Timeline (`LAUNCH`, `TIMELINE`, `_timeline`) counts from launch day, 2 Nov 2026:
  first round closes at 30 days (2 Dec 2026), second round at 60 days if money remains (1 Jan 2027), final report at six
  months (3 May 2027); drawn as one vertical rail with a mark per date (dark once passed, gold with a "next" pill for the next, hollow after), not as boxes. The JS still reads the hash's
  `commons=` lean for an old link, but nothing on the page sets it now.
  `publicbank/commonsmap.py` — the front page's map IS the Commons (2 Nov, replacing the place-twin section there): every
  business of the home pool as a dot in its place (`businesses`: node or application `place_id` → the map file's `c`,
  fanned in a ring when several share a place; dashed = not yet verified), the talukas faint behind, two of the five
  sliders (earn, risk) above; the best-fit proposal for that lean (`twin.tags_for` + the owners' fit rule, client-side)
  draws lines to the businesses it connects (backers and lead filled, built-from dashed: the twin quotes "- Name: need"
  lines) with a hub count; tapping a business shows its need and its proposals. `/commons/<pool>/map.json`; state in the
  hash (`#commons=earn=5,risk=5&biz=`). The owners' own slider answers are never sent. The place twin stays at `/twin`,
  linked from "For the record".
  What cyberneticsociety.com reads as it loads (`assets/site.js` there; a push to that repo's main deploys it): `/commons/<pool>/summary.json`
  (fund in rupees, counts, the board in the live board's order via `_board_props`; `Access-Control-Allow-Origin: *`, a minute's cache; only what the
  public board shows) and `/commons/<pool>/map.svg` (`commonsmap.map_svg`, names escaped). If either fails the page keeps its dated snapshot.
  Scheme-backed proposals: `schemes.CO_FUNDING` is a short hand-kept table (pattern → scheme core name → what it pays);
  `schemes.co_funding(title, text)` resolves it against the catalogue and `core.add_proposal`/`add_twin_draft` store the
  result in `proposals.scheme_json`; the front page row, the board, the table card and the map card show "a scheme could
  carry part of this". `python -m publicbank.schemes --attach-cofunding` backfills open proposals.
  `publicbank/businesses.py` — the BUSINESS twin (2 Nov): a registered firm read against the schemes a firm can draw
  (`candidates`: applicants include Business / entrepreneur, or a portal tag). `schemes.business_tag` (run inside `tag`)
  gives each scheme `biz` = needs (udyam, startup, gst, women_only, sc_st_only, new_unit, young, small, local; `BUSINESS_RULES`),
  sectors (`SECTOR_RULES`) and offer (money | credit | support). `profile(application)` reads the trade off the form's words
  (`TRADE_WORDS`), team size, and the three optional answers the form asks since 2 Nov (`applications.registrations`
  udyam|startup|gst|none and `age_band` new|young|established; the form asks nothing about who the owner is, so `owner_tags`
  stays empty and schemes reserved for women or SC/ST owners stay plausible; never public). The map card and the twin index headline households, people,
  farming and coast; the census SC/ST shares sit last on the twin page, used by the rules, not a headline. `verdict` → eligible |
  plausible (missing or unknown entry ticket, with the step) | unlikely (trade, owner category, size, age mismatch).
  `card(con, node_id)`: counts, one scheme per slot (money, credit, support), the steps that unlock the most, the full list.
  Shown to the owner only: `/n/<node>/schemes` and a card on `/start/<node>/done`. `place_draw` gives the map card counts for
  a place's verified businesses ("eligible for N schemes between them, the step that opens the most"), never who holds what.
  Startup: `main.py`'s lifespan calls `places.warm()` (every body's and roll-up's `statuses_of`, the `across_goa` table, the map
  file; under a second) so the first visitor never pays the compute; `PB_TWIN_WARM=0` skips it. The map section preloads
  `/twin/map.json?v=` and `/twin/businesses.json` from where it sits in the page, draws the coarse state `outline` (in the
  map file, built with the map) with a stroke animation and a wandering gold dot until the data lands, then the real shapes
  fade in; the card counts up the scheme total while its JSON loads. Both stop under prefers-reduced-motion.
- `publicbank/demo.py` — a six-business rehearsal walked to `--stage`; wipes and rebuilds its pool id.
- `publicbank/bot.py` — Telegram: `/start j_<token>` join, `/start l_<token>` link, `/me`, `/status`,
  `/payouts` (treasurer: upi:// button + "Mark paid" → reference), and the round as conversations:
  `/propose`, `/ballot`, `/rank`, `/approve`, `/cancel`. Conversation state is a row in `bot_state`
  (not PTB's in-memory ConversationHandler) because Cloud Run may send the next update to another
  instance. Residents are identified by numeric Telegram id only.
- `publicbank/mcp_server.py` — Agent Village mini-app: 6 tools `publicbank_*`. Auth = `Authorization:
  Bearer PB_APP_TOKEN` + 32-hex `X-Village-Subject`; replays by `Idempotency-Key`. Fails closed.
- `publicbank/main.py` — one ASGI app: `/mcp` → MCP, `/tg/<secret>` → Telegram webhook, rest → web.
  Webhook is registered at startup from `PB_BASE_URL`. `PB_BOT_POLLING=1` for local dev.
- `publicbank/setup_village.py` — seed: pool + residencies + rounds + treasurer + join links.
- `manifest.json`, `skills/publicbank/SKILL.md` — mini-app manifest v2 and the agent skill (sha256 pinned
  in the manifest; re-pin if SKILL.md changes).
- `tests/test_{db,round,web,bot,webhook,whatsapp,pool,apply,twin,summary,contact,app,templates,intake,talk,invite}.py` — plain scripts, `python tests/test_x.py`; each prints `… OK`.
  Run all fifteen before any deploy. They also run against Postgres with `DATABASE_URL` set (`test_db` stubs psycopg
  to exercise the shim's reconnect).

## Hard rules (do not relax)

- Never read the Edge City directory or any resident data the resident did not put here themselves.
  Edge City's team said so explicitly (consent terms). A resident's EdgeOS token is used once, for
  `/humans/me`, and dropped.
- The MCP side never reads an agent's memory/context. Every write is confirmed by the human (see SKILL.md).
- Exports carry no names, Telegram ids, EdgeOS ids, UPI ids or phone numbers; `applications` never leaves `/c/<pool>`.
- Approval counts eligible members, not voters (`eligible_members`: active, never a treasurer). Points sum to 100. Amounts are paise.
- A pool's `pool_ratify`: `every` (each child must pass) or `majority` (more than half of the children that voted pass;
  silence is neither). Children made by `apply`/the seeds use `ratify_pct=51`. Only verified businesses count
  (`affected_children` drops children whose application is not `verified`): they can't ballot or decide until the
  treasurer presses Verify. `freeze_proposals` refuses more than `MAX_PROPOSALS` (16, the allocator's exact limit).
- The fund pays vendors directly: a proposal carries `payee_upi`/`payee_name`; the payout is `vendor` when set, else
  the lead's UPI as a reimbursement. `db.tx` rolls back on BaseException.
- No function in core trusts a caller-supplied identity; transports verify, core receives `member_id`.
- Payouts are purchases or reimbursements against receipts, paid by a person tapping a link. The
  service never holds or moves money and never calls a bank.

## Identity of the author (important)

Commits and anything public are by **Valmiki the Younger <valmiki_the_younger@proton.me>** — the git
`includeIf` config in `~/.gitconfig-tcs` sets this for this folder. The author's real name must not appear
in this repo, its history, docs, or commit trailers. `.claude/settings.json` disables Co-Authored-By; keep
it that way and add no AI-attribution trailers. Prior commits use a fixed timestamp convention
(`GIT_AUTHOR_DATE`/`GIT_COMMITTER_DATE` at 12:00 +05:30 of the day); follow it.

## Deploy (GCP, project `cybernetic-society`, region `asia-southeast1`)

Since 21 Nov the normal deploy is a MERGE TO MAIN: `.github/workflows/test.yml` runs the fifteen suites on every push, and a Cloud
Build trigger runs `node/cloudbuild.yaml` on main (service `publicbank`) and on `staging` (service `publicbank-staging`, its own
database `publicbank_staging` through the secret `DATABASE_URL_STAGING`, `PB_OTP_DEV=1`, min instances 0). The build pushes the
image to Artifact Registry (`asia-southeast1-docker.pkg.dev/cybernetic-society/publicbank/<service>:<sha>`), deploys with the same
flags as deploy.sh, mounts ANTHROPIC_API_KEY / PB_WA_TOKEN / PB_WA_APP_SECRET when those secrets exist, and repoints the seed job
at the same image. The one-time setup (APIs, the registry, Cloud Build's roles, the two triggers, the staging database and secret,
the developer's roles, the domain mapping) is in README.md under Deploy; it has to be run by a project owner, and as of 21 Nov it
has NOT been run yet. The address moves to goa.cyberneticsociety.com (PB_BASE_URL); goa.cyberneticsutra.com and bank. forward
through PB_OLD_HOSTS once the mapping and the DNS CNAME exist. `sh node/deploy.sh` stays as the by-hand fallback.

Live at https://goa.cyberneticsutra.com since 2 Nov 2026 (bank.cyberneticsutra.com forwards there through `PB_OLD_HOSTS`; both are Cloud Run domain mappings) (Cloud Run `publicbank`, Cloud SQL Postgres `publicbank`,
secrets in Secret Manager: `DATABASE_URL`, `PB_SECRET`, `PB_APP_TOKEN`, `TELEGRAM_BOT_TOKEN`).
Bot: `@cybernetic_society_bot`. Treasurer Telegram id is in the seed command history.

```bash
# deploy: `sh node/deploy.sh` (the same command, with --source as the absolute path to node/)
CONN=$(gcloud sql instances describe publicbank --format='value(connectionName)')
gcloud run deploy publicbank --source . --region=asia-southeast1 --allow-unauthenticated \
  --add-cloudsql-instances="$CONN" --min-instances=1 --max-instances=3 --memory=512Mi \
  --set-env-vars="PB_BASE_URL=https://goa.cyberneticsutra.com,PB_OLD_HOSTS=bank.cyberneticsutra.com,PB_BOT_USERNAME=cybernetic_society_bot,EDGEOS_API_BASE=https://api.edgeos.world" \
  --set-secrets="DATABASE_URL=DATABASE_URL:latest,PB_SECRET=PB_SECRET:latest,PB_APP_TOKEN=PB_APP_TOKEN:latest,TELEGRAM_BOT_TOKEN=TELEGRAM_BOT_TOKEN:latest"

# one-off commands against prod (seed, wipes): the job runs the same image with DATABASE_URL
gcloud run jobs update publicbank-seed --region=asia-southeast1 --command=sh --args="-c,<shell string>"
gcloud run jobs execute publicbank-seed --region=asia-southeast1 --wait
gcloud logging read 'resource.type=cloud_run_job AND resource.labels.job_name=publicbank-seed' --limit=30 --format='value(textPayload)' --freshness=10m
```

Deployed 3 Nov 2026 (evening): revision publicbank-00041, by the user from the terminal (the digital-twin note's "write to us" links to the form at https://cyberneticsociety.com/#write, which opens on arrival; the image now holds `publicbank/notify.py`; seed job repointed to the 00041 image, its command still the print-only no-op). cyberneticsociety.com went live on Netlify the same evening, by folder upload from the private `cyberneticsociety.com` repo.
Deployed 3 Nov 2026 (afternoon): revision publicbank-00040 (the Sign in first page and the per-treasurer login link in the new-business notice; seed job on the 00040 image). Its build snapshot was taken before `publicbank/notify.py` existed, so that module is NOT in the 00040 image; the 3 Nov resend for Gramiyo, Sacred Embodiment LLP and Desserts N More was run as an inline script through the seed job instead, with TELEGRAM_BOT_TOKEN mounted for that run and removed after. The job's command was then reset to a print-only no-op: give it a command before executing it.
Deployed 3 Nov 2026 (later): revision publicbank-00039 (no caption under the board; the slide 3 screenshot with all six proposals; seed job repointed to the 00039 image).
Deployed 3 Nov 2026: revision publicbank-00038 (the two decks at /deck/social-welfare and /deck/three-asks with /deck/assets; the Propose your own button into registration; the board showing every proposal in the round, unled AI drafts last; seed job repointed to the 00038 image; 00037 was an intermediate deploy of the same morning).
Deployed 2 Nov 2026: revision publicbank-00036 (no home auto-refresh and a server-side map viewBox so the page no longer jumps; the twin section cut to two paragraphs with a Learn more to the new /notes/what-is-a-digital-twin post; the Timeline rail in place of Where the money stands; "Local businesses vote"; seed job repointed to the 00036 image; federation + WhatsApp adapter + /pay hand-off + reconnecting shim +
the /apply front door in the site's look, /privacy, /apply/goa alias, country selector, matching off, onboarding flow, trade-off sliders, majority ratification, verified-only voting, vendor payees,
the front page as the Commons: fund bar and button, Who's in as seals, the Commons map on the most-backed proposal, the board (every proposal in the round: what businesses put forward or lead, then the unled AI-twin drafts; no caption under it, the Propose your own button follows; since 3 Nov) opening on a tap, "What is an AI digital twin?", "AI twin" pills; registration coarse to fine (place, pin, lane); `places --set-place`; the place twin at /twin (warmed at startup); the move to goa.cyberneticsutra.com with bank. forwarding; required village and lane on registration; Open Graph cards with /og.png, the favicon and the mark; HEAD answered as GET for link crawlers; the business portals in the catalogue, the business twin on the owner's pages, co-funding schemes on new proposals; the shop's address/place on registration; `PB_WA_*` and `ANTHROPIC_API_KEY` not yet set on the service). The four proposals already on prod predate co-funding: `python -m publicbank.schemes --attach-cofunding` through the seed job would backfill them. The `publicbank-seed` job currently runs
`python -m publicbank.demo --stage paid --pool goa-biz-demo --treasurer-telegram <id>`; the demo pool is live
at https://goa.cyberneticsutra.com/b/goa-biz-demo. The real pool `goa-business-commons` (Goa Business Commons, no match: the pot is the pot, one business one vote, two co-signers;
`pool_ratify='majority'` set on prod 30 Oct via the seed job)
exists on prod since 29 Oct; businesses register at https://goa.cyberneticsutra.com/apply/goa (`PB_ALIASES`, default `goa=goa-business-commons`).
Its first round (r_03402c8a498f, pot ₹5,00,000, closes early Dec) opened 29 Oct at the proposals stage. It was made with
`python -m publicbank.setup_businesses --pool goa-business-commons --name "Goa Business Commons" --treasurer-telegram <id>`
(no `--business`: businesses register themselves at `/apply/goa-business-commons`).

Gotchas met: the `publicbank-seed` job keeps whatever image it was last given, NOT the service's: after a deploy, point it at the
service's image (`gcloud run jobs update publicbank-seed --region=asia-southeast1 --image "$(gcloud run services describe publicbank
--region=asia-southeast1 --format='value(spec.template.spec.containers[0].image)')"`) before running new commands through it, or
"No module named …" follows; `--args` splits on commas, so a command with commas needs the `^|^` delimiter (`--args='^|^-c|<cmd>'`);
executing the job re-runs its LAST command, so update first. Pass `--source` as the ABSOLUTE path to `node/` (a `cd node && gcloud run deploy --source .` once
uploaded the repo root, found no Dockerfile, and Buildpacks failed); `gcloud --args` rejects repeated items (hence `sh -c`); `<` in a placeholder breaks `sh`;
Cloud SQL needs `--edition=ENTERPRISE` for `db-f1-micro`; the compute service account needs
`secretmanager.secretAccessor` + `cloudsql.client`; domain mapping needs the apex verified in Search Console.

## Direction (as of 29 Oct 2026)

The Edge City residencies are off the critical path. The deployment is a federation of ~40 Goan businesses
from Ground Floor's programme, each business a node (owner = coordinator, staff = members, one node one
vote in the pool), joined on WhatsApp, run in November through GCCI sessions. The pool is the treasurer's pot (₹5L);
matching (`match_pct`) exists in core and the demo but is OFF for the real pool since 30 Oct: the user never
described matching to the businesses. The form still asks whether a business would chip in; business money never
enters the treasurer's account (each pays its share to the vendor). Strategy, contacts and open questions:
`../../NOTES/edge-city-handoff-2026-10-28.md` (outside git). Built 29 Oct: WhatsApp adapter, pool round across
nodes (co-sign, one vote per node, per-child ratification, contributions + match), needs + twin, live board,
coordinator NEXT in both bots, demo seed. Next: Meta business number + templates (human setup), deploy, seed the
real businesses from Ground Floor's list, a guard at freeze for minimums above the pot, the Postgres run of the suites.

## Priorities (as of 26 Oct 2026, six days of the popup left; superseded above, kept for context)

1. Get one real agent call through the mini-app: register manifest + URL + app token with Edge City's
   mini-app team (they have a Telegram support group). Expect the manifest to need adjusting to the shipped
   spec; `_member()` in mcp_server.py is where auth assumptions live.
2. ~~Propose / ballot / rank / approve inside the Telegram bot~~ — done 26 Oct. Coordinator steps
   (approve members, advance the round) are still on `/c/<node>`.
3. Run one real round in one residency, through to a real UPI payout, before scaling to four.

Not built: the "twin" (offers → draft proposals), feasibility checks, pool-level round UI, EdgeOS app key.
