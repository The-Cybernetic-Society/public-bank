"""
Coordinator Console renderer for root pools (`/c/<pool>?tab=broadcast|drafts|vote|shops`).

Scoped CSS (`Washi & Sumi` Day default + `Moss & Basalt` Night via `@media (prefers-color-scheme: dark)`
or `?theme=night`) is emitted ONLY by `render_pool_console`, leaving public board `/b/` and `/apply/` CSS untouched.
All user-supplied text is escaped with `html.escape(..., quote=True)`.
"""
from __future__ import annotations

import datetime
import html
import os
import urllib.parse
from typing import Any

from . import agent_drafting, broadcast, checkins, core, db, templates, tick_ballot

LIVE_BROADCAST_TEMPLATES = ("commons_welcome", "commons_swap", "commons_link")

_TEMPLATE_LABELS = {
    "commons_welcome": "Welcome",
    "commons_swap": "Swap ask",
    "commons_link": "One-tap link",
}

_IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

_ICON_CHEVRON_DOWN = (
    '<svg class="btn-icon" viewBox="0 0 16 16" aria-hidden="true">'
    '<path d="M4 6l4 4 4-4"/></svg>'
)
_ICON_MESSAGE = (
    '<svg class="btn-icon" viewBox="0 0 16 16" aria-hidden="true">'
    '<path d="M3 3.5h10a1 1 0 0 1 1 1v6.2a1 1 0 0 1-1 1H6.5L3.2 14v-2.3H3a1 1 0 0 1-1-1V4.5a1 1 0 0 1 1-1z"/></svg>'
)
_SUMI_STILL_LIFE = (
    '<svg class="sumi-svg" viewBox="0 0 140 112" aria-hidden="true">'
    '<path d="M16 92c28-1 76-1 108 0"/>'
    '<ellipse cx="70" cy="81" rx="22" ry="10"/>'
    '<ellipse cx="71" cy="64" rx="15" ry="7"/>'
    '<ellipse cx="69" cy="51" rx="9" ry="5"/>'
    '<path d="M104 92c1-18 6-34 15-46"/>'
    '<path d="M109 66c-9-3-16-2-22 2 6 3 13 3 22-2z"/>'
    '</svg>'
)

ADMIN_CSS = """
:root {
  --h-page: #FAF6EF;
  --h-paper: #F2EBDD;
  --h-lift: #EAE1D0;
  --h-surface-deep: #E5DCC9;
  --h-ink: #12212E;
  --h-quiet: #545D63;
  --h-quiet-heavy: #70767B;
  --h-hair: rgba(18, 33, 46, 0.08);
  --h-hair2: rgba(18, 33, 46, 0.24);
  --h-accent: #7A4A3A;
  --h-accent-ink: #5E372A;
  --h-accent-tint: rgba(122, 74, 58, 0.13);
  --h-danger-bg: rgba(178, 78, 62, 0.10);
  --h-danger-ink: #9E3A1B;
  --h-on: #5E7D66;
  --h-risk: #A8763E;
  --h-off: #B24E3E;

  --bg-canvas: var(--h-page);
  --bg-subtle: var(--h-paper);
  --bg-hover: var(--h-lift);
  --bg-deep: var(--h-surface-deep);
  --fg-primary: var(--h-ink);
  --fg-muted: var(--h-quiet);
  --border-hair: var(--h-hair);
  --border-hair2: var(--h-hair2);
  --accent: var(--h-accent);
  --accent-ink: var(--h-accent-ink);
  --accent-tint: var(--h-accent-tint);
  --danger-bg: var(--h-danger-bg);
  --danger-ink: var(--h-danger-ink);

  --dot-on: var(--h-on);
  --dot-risk: var(--h-risk);
  --dot-off: var(--h-off);
  --dot-neutral: var(--h-quiet-heavy);

  --font-serif: "Newsreader", Georgia, serif;
  --font-sans: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  --font-mono: "IBM Plex Mono", ui-monospace, "SF Mono", Menlo, monospace;
  --fs-xs: 12px;
  --fs-sm: 13px;
  --fs-base: 14px;
  --fs-heading: 21px;

  --sp-1: 4px;
  --sp-2: 8px;
  --sp-3: 12px;
  --sp-4: 16px;
  --sp-5: 24px;
  --sp-6: 28px;
  --sp-8: 48px;

  --r-hair: 2px;
  --r-corner: 6px;
  --r-chip: 12px;
  --r-button: 10px;
  --r-dot: 999px;

  --ease-calm: cubic-bezier(0.22, 1, 0.36, 1);
  --dur-press: 60ms;
  --dur-focus: 80ms;
  --dur-fast: 180ms;
  --dur-expand: 360ms;

  --canvas-max: 960px;
  --row-min-h: 44px;
  --dot-size: 6px;
}

@media (prefers-color-scheme: dark) {
  html:not([data-theme="day"]) {
    --h-page: #0E110F;
    --h-paper: #151A17;
    --h-lift: #1B221E;
    --h-surface-deep: #101411;
    --h-ink: #E5E3DD;
    --h-quiet: #939792;
    --h-quiet-heavy: #737874;
    --h-hair: rgba(229, 227, 221, 0.08);
    --h-hair2: rgba(229, 227, 221, 0.21);
    --h-accent: #7FA388;
    --h-accent-ink: #A5C8AD;
    --h-accent-tint: rgba(127, 163, 136, 0.16);
    --h-danger-bg: rgba(196, 99, 82, 0.15);
    --h-danger-ink: #E68567;
    --h-on: #A8E6BE;
    --h-risk: #C49A45;
    --h-off: #C46352;
  }
  html:not([data-theme="day"]) .select {
    background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16' fill='none' stroke='%23939792' stroke-width='1.35' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M4 6l4 4 4-4'/%3E%3C/svg%3E");
  }
}

html[data-theme="night"] {
  --h-page: #0E110F;
  --h-paper: #151A17;
  --h-lift: #1B221E;
  --h-surface-deep: #101411;
  --h-ink: #E5E3DD;
  --h-quiet: #939792;
  --h-quiet-heavy: #737874;
  --h-hair: rgba(229, 227, 221, 0.08);
  --h-hair2: rgba(229, 227, 221, 0.21);
  --h-accent: #7FA388;
  --h-accent-ink: #A5C8AD;
  --h-accent-tint: rgba(127, 163, 136, 0.16);
  --h-danger-bg: rgba(196, 99, 82, 0.15);
  --h-danger-ink: #E68567;
  --h-on: #A8E6BE;
  --h-risk: #C49A45;
  --h-off: #C46352;
}

html[data-theme="night"] .select {
  background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16' fill='none' stroke='%23939792' stroke-width='1.35' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M4 6l4 4 4-4'/%3E%3C/svg%3E");
}

@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after {
    animation-duration: 1ms !important;
    transition-duration: 1ms !important;
  }
}

*, *::before, *::after { box-sizing: border-box; }
[hidden] { display: none !important; }

html, body {
  margin: 0;
  padding: 0;
  background: var(--bg-canvas);
  color: var(--fg-primary);
  font-family: var(--font-sans);
  font-size: var(--fs-base);
  line-height: 1.45;
  -webkit-font-smoothing: antialiased;
  -moz-osx-font-smoothing: grayscale;
  font-variant-numeric: tabular-nums;
}

button, input, textarea, select {
  font-family: var(--font-sans);
  font-variant-numeric: tabular-nums;
  color: inherit;
}

a { color: inherit; text-decoration: none; }

.app-frame {
  width: 100%;
  min-height: 100vh;
  background: var(--bg-canvas);
  overflow-x: hidden;
}

.app-shell {
  max-width: var(--canvas-max);
  margin: 0 auto;
  padding: var(--sp-5) var(--sp-5) var(--sp-6);
}

.stage-strip {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  padding-bottom: var(--sp-4);
  border-bottom: 1px solid var(--border-hair);
  min-height: 40px;
}

.stage-strip__line {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2);
  font-size: var(--fs-sm);
  color: var(--fg-muted);
  letter-spacing: -0.01em;
}

.stage-strip__title { color: var(--fg-primary); font-weight: 600; }
.stage-strip__sep { color: var(--fg-muted); user-select: none; }
.stage-strip__metric { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }

.dot {
  display: inline-block;
  width: var(--dot-size);
  height: var(--dot-size);
  border-radius: var(--r-dot);
  flex-shrink: 0;
}
.dot--ok { background: var(--dot-on); }
.dot--warn { background: var(--dot-risk); }
.dot--err { background: var(--dot-off); }
.dot--neutral { background: var(--dot-neutral); }

.tab-rail {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-4);
  border-bottom: 1px solid var(--border-hair);
  margin-bottom: var(--sp-5);
}

.tab-list {
  display: flex;
  align-items: center;
  gap: var(--sp-5);
  overflow-x: auto;
  scrollbar-width: none;
}
.tab-list::-webkit-scrollbar { display: none; }

.tab-btn {
  position: relative;
  appearance: none;
  background: none;
  border: 0;
  padding: var(--sp-3) 0;
  min-height: 44px;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-family: var(--font-mono);
  font-size: var(--fs-xs);
  font-weight: 500;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--fg-muted);
  cursor: pointer;
  white-space: nowrap;
  transition: color var(--dur-fast) var(--ease-calm), opacity var(--dur-press) ease;
}
.tab-btn:hover { color: var(--fg-primary); }
.tab-btn:active { opacity: 0.55; }
.tab-btn[aria-selected="true"] { color: var(--fg-primary); }
.tab-btn[aria-selected="true"]::after {
  content: "";
  position: absolute;
  left: 0;
  right: 0;
  bottom: -1px;
  height: 2px;
  background: var(--accent);
}

.tab-count {
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--fg-muted);
  font-weight: 400;
  letter-spacing: 0.02em;
}
.tab-btn[aria-selected="true"] .tab-count { color: var(--fg-primary); }

.work-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--sp-3);
  min-height: 44px;
  margin-bottom: var(--sp-3);
}

.work-head__summary {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: var(--sp-3);
  font-size: var(--fs-sm);
  color: var(--fg-muted);
}

.work-head__title {
  font-family: var(--font-serif);
  font-size: var(--fs-heading);
  font-weight: 500;
  letter-spacing: -0.015em;
  line-height: 1.2;
  color: var(--fg-primary);
}

.metric-pair {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: var(--fs-xs);
  color: var(--fg-muted);
}

.work-head__actions {
  display: flex;
  align-items: flex-start;
  flex-wrap: wrap;
  gap: var(--sp-2);
  flex-shrink: 0;
}

.confirm-details {
  display: inline-block;
}
summary.btn-danger {
  list-style: none;
}
summary.btn-danger::-webkit-details-marker {
  display: none;
}
.confirm-details__form {
  margin: var(--sp-2) 0 0;
  display: flex;
  justify-content: flex-end;
}

.inline-form {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2);
  margin: 0;
}

.btn-primary, .btn-ghost, .btn-quiet, .btn-danger {
  appearance: none;
  box-shadow: none;
  background: transparent;
  border-radius: var(--r-button);
  min-height: 44px;
  min-width: 44px;
  font-family: var(--font-mono);
  font-size: 11px;
  font-weight: 500;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  white-space: nowrap;
  transition: opacity var(--dur-press) ease, background-color var(--dur-fast) var(--ease-calm);
}

.btn-primary {
  border: 1.25px solid var(--accent-ink);
  color: var(--accent-ink);
  padding: 0 var(--sp-4);
}
.btn-primary:hover:not(:disabled) { background: var(--accent-tint); }
.btn-primary:active:not(:disabled) { opacity: 0.55; }
.btn-primary:disabled { opacity: 0.34; cursor: not-allowed; }

.btn-ghost, .btn-quiet {
  border: 1px solid var(--border-hair2);
  color: var(--fg-primary);
  padding: 0 var(--sp-3);
}
.btn-ghost:hover:not(:disabled), .btn-quiet:hover:not(:disabled) { background: var(--bg-subtle); }
.btn-ghost:active:not(:disabled), .btn-quiet:active:not(:disabled) { opacity: 0.55; }
.btn-ghost:disabled, .btn-quiet:disabled { opacity: 0.36; cursor: not-allowed; }

.draft-editor .btn-ghost:hover:not(:disabled),
.disclosure__body .btn-ghost:hover:not(:disabled) { background: var(--bg-hover); }

.btn-danger {
  border: 1px solid var(--danger-ink);
  color: var(--danger-ink);
  padding: 0 var(--sp-3);
}
.btn-danger:hover:not(:disabled) { background: var(--danger-bg); }
.btn-danger:active:not(:disabled) { opacity: 0.55; }

.btn-icon-only {
  min-width: 44px;
  min-height: 44px;
  padding: 0;
  border-radius: var(--r-button);
}

.btn-icon {
  width: 15px;
  height: 15px;
  stroke: currentColor;
  stroke-width: 1.35;
  fill: none;
  stroke-linecap: round;
  stroke-linejoin: round;
  flex-shrink: 0;
}

.inline-surface {
  background: var(--bg-subtle);
  border-top: 1px solid var(--border-hair);
  border-bottom: 1px solid var(--border-hair);
  padding: var(--sp-4);
  margin-bottom: var(--sp-4);
}

.notice-strip {
  background: var(--bg-subtle);
  border-top: 1px solid var(--border-hair);
  border-bottom: 1px solid var(--border-hair);
  padding: var(--sp-3) var(--sp-4);
  margin-bottom: var(--sp-4);
  font-size: var(--fs-sm);
  color: var(--fg-primary);
  display: flex;
  align-items: center;
  gap: var(--sp-2);
}

.mono {
  font-family: var(--font-mono);
  font-size: var(--fs-xs);
  letter-spacing: -0.01em;
}

.preview-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  margin-bottom: var(--sp-2);
  font-size: var(--fs-xs);
  color: var(--fg-muted);
}

.msg-plain {
  font-size: var(--fs-base);
  line-height: 1.55;
  color: var(--fg-primary);
  white-space: pre-wrap;
  margin: 0 0 var(--sp-3);
}

.preview-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--sp-3);
  padding-top: var(--sp-3);
  border-top: 1px solid var(--border-hair);
}

.worklist { border-top: 1px solid var(--border-hair); }
.row { border-bottom: 1px solid var(--border-hair); }

.row__main {
  display: grid;
  align-items: center;
  gap: var(--sp-3);
  min-height: var(--row-min-h);
  padding: var(--sp-2) 0;
}

details.row > summary.row__main { list-style: none; cursor: pointer; }
details.row > summary.row__main::-webkit-details-marker { display: none; }
details.row > summary.row__main:hover { background: var(--bg-subtle); }
details.row[open] > summary.row__main { background: var(--bg-subtle); }

.row--broadcast .row__main { grid-template-columns: 14px minmax(0, 1.3fr) minmax(0, 1fr) 184px; }
.row--draft .row__main { grid-template-columns: 14px minmax(0, 1fr) 140px 64px 88px 68px; }
.row--vote .row__main { grid-template-columns: 14px minmax(0, 1fr) 68px 56px 88px; }
.row--shop .row__main { grid-template-columns: 14px minmax(0, 1.3fr) minmax(0, 1fr) 44px 140px; }
.row--receipt .row__main { grid-template-columns: 14px minmax(0, 1.2fr) minmax(0, 1fr) 88px 88px; }
.row--summary .row__main { grid-template-columns: 14px minmax(0, 1fr) 64px; }
.row--checkin .row__main { grid-template-columns: 14px minmax(0, 1fr) auto auto; align-items: start; }
.row--checkin .row__dot-cell { padding-top: 7px; }
.checkin-notes {
  list-style: none;
  margin: var(--sp-2) 0 0;
  padding: 0 0 0 var(--sp-3);
  border-left: 1px solid var(--border-hair2);
  display: grid;
  gap: var(--sp-1);
}
.checkin-note {
  font-size: var(--fs-xs);
  color: var(--fg-muted);
  line-height: 1.45;
  display: flex;
  gap: var(--sp-2);
  align-items: baseline;
}
.checkin-note__ans {
  text-transform: uppercase;
  color: var(--fg-primary);
  flex-shrink: 0;
}

.row__dot-cell {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 14px;
}

.row__title {
  font-weight: 500;
  color: var(--fg-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}

.row__sub {
  font-size: var(--fs-xs);
  color: var(--fg-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}

.row--receipt .row__sub {
  white-space: normal;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  line-height: 1.4;
}

.row__num {
  font-size: var(--fs-sm);
  color: var(--fg-primary);
  text-align: right;
  white-space: nowrap;
}

.row__muted-num {
  font-size: var(--fs-xs);
  color: var(--fg-muted);
  text-align: right;
  white-space: nowrap;
}

.row__leader { text-align: left; overflow: hidden; text-overflow: ellipsis; }

.row__actions {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 6px;
}
.row__actions form { margin: 0; }

.draft-editor {
  background: var(--bg-subtle);
  border-top: 1px solid var(--border-hair);
  padding: var(--sp-4);
  display: grid;
  gap: var(--sp-3);
}

.field-grid {
  display: grid;
  grid-template-columns: 1fr 160px;
  gap: var(--sp-3);
}

.field { display: grid; gap: var(--sp-1); }
.field__label { font-size: var(--fs-xs); color: var(--fg-muted); font-weight: 500; }

.input, .textarea, .select {
  width: 100%;
  min-height: 44px;
  background: var(--bg-canvas);
  border: 1px solid var(--border-hair2);
  border-radius: var(--r-chip);
  padding: 10px var(--sp-3);
  font-size: var(--fs-sm);
  color: var(--fg-primary);
  transition: border-color var(--dur-focus) var(--ease-calm);
}
.input:focus, .textarea:focus, .select:focus { outline: none; border-color: var(--accent); }

.select {
  appearance: none;
  -webkit-appearance: none;
  padding-right: 34px;
  background-color: var(--bg-canvas);
  background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16' fill='none' stroke='%23545D63' stroke-width='1.35' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M4 6l4 4 4-4'/%3E%3C/svg%3E");
  background-repeat: no-repeat;
  background-position: right 10px center;
  background-size: 15px 15px;
}

.input--compact, .select--compact {
  width: auto;
  min-width: 132px;
  max-width: 180px;
  min-height: 44px;
  padding: 0 var(--sp-3);
}
.select--compact { padding-right: 34px; }

.textarea { min-height: 92px; resize: vertical; line-height: 1.5; }
.textarea--compact { min-height: 44px; resize: vertical; line-height: 1.45; }

.editor-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--sp-3);
  padding-top: var(--sp-2);
}

.consent-readout {
  display: inline-flex;
  align-items: center;
  gap: var(--sp-2);
  font-size: var(--fs-xs);
  color: var(--fg-muted);
}

.tick-meter {
  width: 68px;
  height: 3px;
  background: var(--border-hair);
  border-radius: var(--r-dot);
  overflow: hidden;
}
.tick-meter__fill { height: 100%; background: var(--accent); }

.tally-section {
  margin-top: var(--sp-5);
  border-top: 1px solid var(--border-hair);
  padding-top: var(--sp-4);
}
.tally-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--sp-2);
  margin-bottom: var(--sp-3);
  font-size: var(--fs-sm);
  color: var(--fg-muted);
}
.tally-head__title {
  font-family: var(--font-serif);
  font-size: 18px;
  font-weight: 500;
  color: var(--fg-primary);
  margin-right: var(--sp-2);
}

.disclosure {
  margin-top: var(--sp-5);
  border-top: 1px solid var(--border-hair);
}
.disclosure__trigger {
  width: 100%;
  list-style: none;
  background: transparent;
  border: 0;
  padding: var(--sp-3) 0;
  min-height: 44px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: var(--fs-xs);
  font-weight: 500;
  color: var(--fg-muted);
  cursor: pointer;
}
.disclosure__trigger::-webkit-details-marker { display: none; }
.disclosure__trigger:hover { color: var(--fg-primary); }

.disclosure__body {
  background: var(--bg-subtle);
  border-top: 1px solid var(--border-hair);
  padding: var(--sp-3) var(--sp-4);
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--sp-3);
}

.members-strip { margin-bottom: var(--sp-4); }
.section-kicker {
  font-size: var(--fs-xs);
  font-weight: 500;
  color: var(--fg-muted);
  padding: 0 0 var(--sp-2) 0;
}

.empty-note {
  margin: 0;
  padding: var(--sp-3) 0;
  color: var(--fg-muted);
  font-size: var(--fs-sm);
}

.empty-canvas {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  min-height: 240px;
  padding: var(--sp-6) var(--sp-4);
  color: var(--fg-muted);
  font-size: var(--fs-sm);
  gap: var(--sp-3);
}
.sumi-svg {
  width: 140px;
  height: 112px;
  stroke: var(--fg-primary);
  stroke-width: 1.35;
  fill: none;
  stroke-linecap: round;
  stroke-linejoin: round;
  opacity: 0.32;
}

@media (max-width: 720px) {
  .app-shell { padding: var(--sp-4) var(--sp-4) var(--sp-8); }
  .tab-list { gap: var(--sp-4); }
  .btn-primary, .btn-ghost, .btn-quiet, .btn-danger { min-height: 44px; min-width: 44px; padding: 0 var(--sp-3); }
  .confirm-details__form { justify-content: flex-start; }
  .row__title { white-space: normal; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; }
  .row--broadcast .row__main { grid-template-columns: 14px minmax(0, 1fr) auto; }
  .row--broadcast .row__sub { display: none; }
  .row--draft .row__main { grid-template-columns: 14px minmax(0, 1fr) auto auto; }
  .row--draft .row__leader, .row--draft .row__hash { display: none; }
  .row--vote .row__main { grid-template-columns: 14px minmax(0, 1fr) auto auto; }
  .row--vote .tick-meter { display: none; }
  .row--shop .row__main { grid-template-columns: 14px minmax(0, 1fr) auto; }
  .row--shop .row__need, .row--shop .row__team { display: none; }
  .row--receipt .row__main { grid-template-columns: 14px minmax(0, 1fr) auto auto; }
  .row--receipt .row__sub { display: none; }
  .row--checkin .row__main { grid-template-columns: 14px minmax(0, 1fr); }
  .row--checkin .row__reply-count { display: none; }
  .row--checkin .row__actions { grid-column: 2; justify-content: flex-start; margin-top: var(--sp-2); }
  .field-grid { grid-template-columns: 1fr; }
  .draft-editor { padding: var(--sp-3); }
  .input--compact, .select--compact { max-width: none; flex: 1 1 140px; }
}
"""


def esc(s: Any) -> str:
    """Strict HTML attribute + body escaping (escapes &, <, >, ", ')."""
    return html.escape("" if s is None else str(s), quote=True)


def _inr(paise: int) -> str:
    from .convo import rupees
    return rupees(int(paise or 0))


def _fmt_ist_hm(ts: int | None) -> str:
    if not ts:
        return ""
    return datetime.datetime.fromtimestamp(int(ts), _IST).strftime("%H:%M")


def broadcast_params_for(con, pool: dict, tpl: str):
    """Build template parameter callable for `LIVE_BROADCAST_TEMPLATES` strictly using `con`."""
    if tpl not in LIVE_BROADCAST_TEMPLATES:
        raise core.PBError(
            "unsupported_template",
            f"Template {tpl} is not enabled for live broadcasts.",
        )
    if tpl == "commons_swap":
        return lambda r: [r["node"]["name"]]
    if tpl == "commons_link":
        return lambda r: [(r.get("member") or {}).get("display") or r["node"]["name"]]
    t_spec, _ = broadcast._template_spec(tpl)
    ex = [str(x) for x in (t_spec.get("example") or [])]
    rnd = core.current_round(con, pool["id"])
    budget = _inr(core.spendable_budget(con, rnd) or rnd["budget_paise"]).lstrip("₹") if rnd else (ex[3] if len(ex) > 3 else "0")
    return lambda r: [
        (r.get("member") or {}).get("display") or r["node"]["name"],
        r["node"]["name"],
        pool["name"],
        budget,
    ]


def _default_campaign_and_template(con, pool_id: str, q_campaign: str | None, q_template: str | None) -> tuple[str, str]:
    last = db.row(
        con.execute(
            """SELECT b.campaign, b.template FROM broadcast_log b
               JOIN nodes n ON n.id = b.node_id
               WHERE n.parent_id = ?
               ORDER BY b.sent_at DESC LIMIT 1""",
            (pool_id,),
        ).fetchone()
    )
    campaign = (q_campaign or (last["campaign"] if last else "") or "jan-1-welcome").strip()[:80]
    if not campaign:
        campaign = "jan-1-welcome"
    raw_tpl = (q_template or (last["template"] if last else "") or "commons_welcome").strip().lower()
    template = raw_tpl if raw_tpl in LIVE_BROADCAST_TEMPLATES else "commons_welcome"
    return campaign, template


def _render_broadcast_panel(
    con,
    pool: dict,
    *,
    campaign: str,
    template: str,
    preview_open: bool,
    verified_recs: list[dict],
    hidden: bool,
) -> str:
    pool_id = pool["id"]
    kids_by_id = {k["id"]: k for k in core.children(con, pool_id)}
    apps_by_node = {a["node_id"]: a for a in core.applications_of(con, pool_id) if a.get("node_id")}
    logs_by_node = {
        r["node_id"]: r
        for r in db.rows(
            con.execute(
                """SELECT b.* FROM broadcast_log b
                   JOIN nodes n ON n.id = b.node_id
                   WHERE n.parent_id = ? AND b.campaign = ?""",
                (pool_id, campaign),
            ).fetchall()
        )
    }

    sent_n = failed_n = nc_n = 0
    rows_data: list[dict] = []
    seen_nodes: set[str] = set()
    for rec in verified_recs:
        nid = rec["node_id"]
        seen_nodes.add(nid)
        log = logs_by_node.get(nid)
        st = log["status"] if log else "pending"
        if st == "sent":
            sent_n += 1
        elif st == "failed":
            failed_n += 1
        elif st in ("unknown", "sending"):
            nc_n += 1
        app = rec.get("application") or apps_by_node.get(nid) or {}
        rows_data.append({
            "node_id": nid,
            "name": rec["node"]["name"],
            "sub": app.get("about") or app.get("need") or "",
            "status": st,
            "sent_at": log.get("sent_at") if log else None,
        })
    for nid, log in logs_by_node.items():
        if nid in seen_nodes or nid not in kids_by_id:
            continue
        st = log["status"]
        if st == "sent":
            sent_n += 1
        elif st == "failed":
            failed_n += 1
        elif st in ("unknown", "sending"):
            nc_n += 1
        app = apps_by_node.get(nid) or {}
        rows_data.append({
            "node_id": nid,
            "name": kids_by_id[nid]["name"],
            "sub": app.get("about") or app.get("need") or "",
            "status": st,
            "sent_at": log.get("sent_at"),
        })

    rank_order = {"failed": 0, "unknown": 1, "sending": 1, "pending": 2, "sent": 3}
    rows_data.sort(key=lambda x: (rank_order.get(x["status"], 4), x["name"].lower()))

    preview_html = ""
    if preview_open:
        dry = broadcast.run(
            con,
            pool_id,
            campaign,
            template,
            broadcast_params_for(con, pool, template),
            dry_run=True,
        )
        t_spec = templates.get(template)
        items = dry.get("items") or []
        to_send = [it for it in items if it.get("status") in ("pending", "failed")]
        sample_items = to_send or items
        if sample_items:
            msg_body = templates.fill(t_spec["body"], sample_items[0]["params"])
        else:
            msg_body = templates.fill(t_spec["body"], t_spec.get("example") or [])
        h_val = dry["approval_hash"]
        to_send_n = len(to_send)
        confirm_disabled = "disabled" if not items else ""
        preview_html = (
            '<div class="inline-surface">'
            '<div class="preview-header">'
            f'<span>WhatsApp · {esc(template)} · {dry["recipients"]} verified ({to_send_n} to send)</span>'
            '</div>'
            f'<p class="msg-plain">{esc(msg_body)}</p>'
            '<div class="preview-footer">'
            f'<span class="mono">{to_send_n} to send</span>'
            f'<form method="post" action="/c/{esc(pool_id)}/broadcast/confirm" style="margin:0">'
            f'<input type="hidden" name="campaign" value="{esc(campaign)}">'
            f'<input type="hidden" name="template" value="{esc(template)}">'
            f'<input type="hidden" name="approval_hash" value="{esc(h_val)}">'
            f'<button type="submit" class="btn-primary" {confirm_disabled}>Confirm send · {esc(h_val[:6])}</button>'
            '</form></div></div>'
        )

    tpl_opts = "".join(
        f'<option value="{esc(t)}" {"selected" if t == template else ""}>{esc(_TEMPLATE_LABELS.get(t, t))}</option>'
        for t in LIVE_BROADCAST_TEMPLATES
    )
    if preview_open:
        close_url = (
            f"/c/{esc(pool_id)}?tab=broadcast&campaign={esc(urllib.parse.quote(campaign))}"
            f"&template={esc(urllib.parse.quote(template))}"
        )
        action_controls = f'<a href="{close_url}" class="btn-quiet">Close</a>'
    else:
        action_controls = (
            f'<form method="post" action="/c/{esc(pool_id)}/broadcast/preview" class="inline-form">'
            f'<select name="template" class="select select--compact" aria-label="Broadcast template">{tpl_opts}</select>'
            f'<input type="text" name="campaign" value="{esc(campaign)}" class="input input--compact" aria-label="Campaign name">'
            '<button type="submit" class="btn-primary">Preview send</button>'
            '</form>'
        )

    list_html = ""
    if not rows_data:
        list_html = f'<div class="empty-canvas" role="status" aria-label="No verified shops yet">{_SUMI_STILL_LIFE}</div>'
    else:
        items_html = []
        for r in rows_data:
            st = r["status"]
            if st == "sent":
                dot_cls, dot_lbl = "dot--ok", "sent"
                act_html = f'<span class="row__muted-num">{esc(_fmt_ist_hm(r["sent_at"]) or "sent")}</span>'
            elif st in ("unknown", "sending"):
                dot_cls, dot_lbl = "dot--warn", "needs_check"
                act_html = (
                    f'<form method="post" action="/c/{esc(pool_id)}/broadcast/resolve">'
                    f'<input type="hidden" name="campaign" value="{esc(campaign)}">'
                    f'<input type="hidden" name="template" value="{esc(template)}">'
                    f'<input type="hidden" name="node_id" value="{esc(r["node_id"])}">'
                    f'<input type="hidden" name="outcome" value="sent">'
                    '<button type="submit" class="btn-ghost">Mark sent</button></form>'
                    f'<form method="post" action="/c/{esc(pool_id)}/broadcast/resolve">'
                    f'<input type="hidden" name="campaign" value="{esc(campaign)}">'
                    f'<input type="hidden" name="template" value="{esc(template)}">'
                    f'<input type="hidden" name="node_id" value="{esc(r["node_id"])}">'
                    f'<input type="hidden" name="outcome" value="retry">'
                    '<button type="submit" class="btn-ghost">Retry</button></form>'
                )
            elif st == "failed":
                dot_cls, dot_lbl = "dot--err", "failed"
                act_html = (
                    f'<form method="post" action="/c/{esc(pool_id)}/broadcast/preview">'
                    f'<input type="hidden" name="campaign" value="{esc(campaign)}">'
                    f'<input type="hidden" name="template" value="{esc(template)}">'
                    '<button type="submit" class="btn-ghost">Retry</button></form>'
                )
            else:
                dot_cls, dot_lbl = "dot--neutral", "pending"
                act_html = '<span class="row__muted-num">pending</span>'

            items_html.append(
                '<div class="row row--broadcast" role="listitem"><div class="row__main">'
                f'<div class="row__dot-cell"><span class="dot {dot_cls}" aria-label="{esc(dot_lbl)}" title="{esc(dot_lbl)}"></span></div>'
                f'<div class="row__title">{esc(r["name"])}</div>'
                f'<div class="row__sub">{esc(r["sub"])}</div>'
                f'<div class="row__actions">{act_html}</div>'
                '</div></div>'
            )
        list_html = f'<div class="worklist" role="list">{"".join(items_html)}</div>'

    hid = " hidden" if hidden else ""
    return (
        f'<section id="panel-broadcast" role="tabpanel" aria-label="Broadcast"{hid}>'
        '<div class="work-head">'
        '<div class="work-head__summary">'
        f'<span class="work-head__title">{esc(campaign)}</span>'
        f'<span class="metric-pair"><span class="dot dot--ok" aria-label="Sent"></span><span>{sent_n}</span></span>'
        f'<span class="metric-pair"><span class="dot dot--err" aria-label="Failed"></span><span>{failed_n}</span></span>'
        f'<span class="metric-pair"><span class="dot dot--warn" aria-label="Needs check"></span><span>{nc_n}</span></span>'
        '</div>'
        f'<div class="work-head__actions">{action_controls}</div>'
        '</div>'
        f'{preview_html}'
        f'{list_html}'
        '</section>'
    )


def _render_drafts_panel(
    con,
    pool: dict,
    rnd: dict | None,
    *,
    selected_draft_id: str | None,
    hidden: bool,
) -> str:
    pool_id = pool["id"]
    drafts = [d for d in agent_drafting.list_drafts(con, rnd["id"]) if d["status"] != "withdrawn"] if rnd else []
    summaries = agent_drafting.list_summaries(con, pool_id, status="approved")
    open_needs = core.needs_of(con, pool_id)
    twin_n = (
        db.row(con.execute("SELECT COUNT(*) AS c FROM proposals WHERE round_id=? AND source='twin'", (rnd["id"],)).fetchone())["c"]
        if rnd else 0
    )

    agreed_n = 0
    first_pending_id = next((d["id"] for d in drafts if d["status"] == "pending_approval"), None)
    active_id = selected_draft_id if (selected_draft_id and any(d["id"] == selected_draft_id for d in drafts)) else first_pending_id

    node_names = {k["id"]: k["name"] for k in core.children(con, pool_id)}
    member_names: dict[str, str] = {}

    draft_rows_html = []
    for d in drafts:
        sig_match = bool(
            d.get("lead_consented_by")
            and d.get("lead_consent_hash")
            and d["lead_consent_hash"] == agent_drafting._lead_consent_hash(
                d["title"], d["text"], int(d["cost_paise"] or 0), d.get("usage_rule") or ""
            )
        )
        if d["status"] == "approved" or sig_match:
            agreed_n += 1
        if d["status"] == "approved":
            dot_cls, dot_lbl = "dot--ok", "Approved to ballot"
        elif d["status"] == "rejected":
            dot_cls, dot_lbl = "dot--neutral", "Rejected"
        elif sig_match:
            dot_cls, dot_lbl = "dot--ok", "Leader agreed"
        else:
            dot_cls, dot_lbl = "dot--warn", "Waiting leader consent"

        lead_label = "Unassigned"
        if d.get("lead_node_id") and d["lead_node_id"] in node_names:
            lead_label = node_names[d["lead_node_id"]]
        elif d.get("lead_consented_by"):
            mid = d["lead_consented_by"]
            if mid not in member_names:
                mr = db.row(con.execute("SELECT display FROM members WHERE id=?", (mid,)).fetchone())
                member_names[mid] = (mr["display"] if mr and mr.get("display") else mid[:8])
            lead_label = member_names[mid]

        sup_n = len(db.j(d.get("supporting_nodes"), []))
        cost_rupees = int(d.get("cost_paise") or 0) // 100
        hash_txt = f'#{d["lead_consent_hash"][:6]}' if sig_match else "—"
        is_open = (d["id"] == active_id)
        open_attr = " open" if is_open else ""
        can_approve = (d["status"] == "pending_approval" and sig_match and bool(rnd and rnd["status"] == "proposals"))
        approve_btn = (
            f'<button type="submit" formaction="/c/{esc(pool_id)}/drafts/approve" class="btn-primary" '
            f'{"disabled" if not can_approve else ""}>Approve to ballot</button>'
            if d["status"] == "pending_approval"
            else f'<span class="mono">{esc(d["status"])}</span>'
        )
        save_btn = (
            '<button type="submit" class="btn-ghost">Save draft</button>'
            if d["status"] == "pending_approval"
            else ""
        )

        draft_rows_html.append(
            f'<details class="row row--draft"{open_attr}>'
            '<summary class="row__main">'
            f'<div class="row__dot-cell"><span class="dot {dot_cls}" aria-label="{esc(dot_lbl)}" title="{esc(dot_lbl)}"></span></div>'
            f'<div class="row__title">{esc(d["title"])}</div>'
            f'<div class="row__muted-num row__leader">{esc(lead_label)}</div>'
            f'<div class="row__muted-num">{sup_n} shops</div>'
            f'<div class="row__num">{esc(_inr(int(d.get("cost_paise") or 0)))}</div>'
            f'<div class="row__muted-num mono row__hash">{esc(hash_txt)}</div>'
            '</summary>'
            '<div class="draft-editor">'
            f'<form method="post" action="/c/{esc(pool_id)}/drafts/update" style="display:grid;gap:var(--sp-3);margin:0">'
            f'<input type="hidden" name="draft_id" value="{esc(d["id"])}">'
            '<div class="field-grid">'
            '<label class="field"><span class="field__label">Title</span>'
            f'<input type="text" name="title" class="input" value="{esc(d["title"])}" required>'
            '</label>'
            '<label class="field"><span class="field__label">Cost (₹)</span>'
            f'<input type="number" name="cost_rupees" min="0" step="1" class="input" value="{cost_rupees}" required>'
            '</label>'
            '</div>'
            '<label class="field"><span class="field__label">Proposal</span>'
            f'<textarea name="text" rows="4" class="textarea" required>{esc(d["text"])}</textarea>'
            '</label>'
            '<label class="field"><span class="field__label">Usage rule</span>'
            f'<textarea name="usage_rule" rows="1" class="textarea textarea--compact">{esc(d.get("usage_rule") or "")}</textarea>'
            '</label>'
            '<div class="editor-bar">'
            '<span class="consent-readout">'
            f'<span class="dot {"dot--ok" if sig_match else "dot--warn"}" aria-label="{esc(dot_lbl)}"></span>'
            f'<span>{esc(lead_label)}</span>'
            f'<span class="mono">{esc(hash_txt)}</span>'
            '</span>'
            f'<div class="row__actions">{save_btn}{approve_btn}</div>'
            '</div>'
            '</form></div></details>'
        )

    if draft_rows_html:
        list_html = f'<div class="worklist" role="list">{"".join(draft_rows_html)}</div>'
    elif summaries or open_needs or twin_n:
        list_html = '<p class="empty-note" role="status">No AI drafts yet in this round.</p>'
    else:
        list_html = (
            f'<div class="empty-canvas" role="status" aria-label="No AI drafts yet in this round">{_SUMI_STILL_LIFE}</div>'
        )

    sum_rows = "".join(
        '<div class="row row--summary" role="listitem"><div class="row__main">'
        '<div class="row__dot-cell"><span class="dot dot--ok" aria-label="Approved summary"></span></div>'
        f'<div class="row__title">{esc(s["public_summary"])}</div>'
        f'<div class="row__muted-num mono">{i:02d}</div>'
        '</div></div>'
        for i, s in enumerate(summaries, 1)
    )
    summaries_disclosure = (
        '<details class="disclosure">'
        f'<summary class="disclosure__trigger"><span>approved summaries ({len(summaries)})</span>{_ICON_CHEVRON_DOWN}</summary>'
        f'<div class="worklist" role="list">{sum_rows or "<p class=empty-note>No approved summaries yet.</p>"}</div>'
        '</details>'
    )

    twin_disclosure = (
        '<details class="disclosure">'
        f'<summary class="disclosure__trigger"><span>The twin · {len(open_needs)} open need{"s" if len(open_needs) != 1 else ""} · {twin_n} draft{"s" if twin_n != 1 else ""} in this round</span>{_ICON_CHEVRON_DOWN}</summary>'
        '<div class="disclosure__body">'
        f'<span class="row__sub">{len(open_needs)} open need{"s" if len(open_needs) != 1 else ""} from {len({n["node_id"] for n in open_needs})} businesses · {twin_n} twin proposal{"s" if twin_n != 1 else ""} in this round.</span>'
        f'<form method="post" action="/c/{esc(pool_id)}/twin" style="margin:0">'
        '<input type="hidden" name="tab" value="drafts">'
        '<button type="submit" class="btn-ghost">Draft proposals from needs</button>'
        '</form>'
        '</div></details>'
    )

    can_synth = bool(rnd and rnd["status"] == "proposals")
    synth_btn = (
        f'<form method="post" action="/c/{esc(pool_id)}/drafts/synthesize" style="margin:0">'
        f'<button type="submit" class="btn-ghost" {"disabled" if not can_synth else ""}>Draft ideas</button>'
        '</form>'
    )

    hid = " hidden" if hidden else ""
    return (
        f'<section id="panel-drafts" role="tabpanel" aria-label="Drafts"{hid}>'
        '<div class="work-head">'
        '<div class="work-head__summary">'
        '<span class="work-head__title">AI Drafts</span>'
        f'<span class="metric-pair"><span class="dot dot--ok" aria-label="Ready"></span><span>{agreed_n}/{len(drafts)}</span></span>'
        '</div>'
        f'<div class="work-head__actions">{synth_btn}</div>'
        '</div>'
        f'{list_html}'
        f'{summaries_disclosure}'
        f'{twin_disclosure}'
        '</section>'
    )


def _render_checkins_disclosure(con, pool_id: str) -> str:
    items = checkins.console_checkins(con, pool_id)
    if not items:
        return ""
    ci_rows_html = []
    for item in items:
        is_open = item["status"] == "open"
        dot_cls = "dot--ok" if is_open else "dot--neutral"
        dot_lbl = "Open check-in" if is_open else "Closed check-in"
        tot = item["total"]
        counts_txt = f"{item['kind']} · {item['status']} · {item['yes']} yes · {item['no']} no"
        notes_html = ""
        if item["notes"]:
            note_lis = "".join(
                f'<li class="checkin-note"><span class="mono checkin-note__ans">{esc(n["answer"])}</span>'
                f'<span>{esc(n["note"])}</span></li>'
                for n in item["notes"]
            )
            notes_html = f'<ul class="checkin-notes">{note_lis}</ul>'
        if is_open:
            action_html = (
                f'<form method="post" action="/c/{esc(pool_id)}/checkins/close" style="margin:0">'
                f'<input type="hidden" name="checkin_id" value="{esc(item["id"])}">'
                '<button type="submit" class="btn-ghost">Close check-in</button>'
                '</form>'
            )
        else:
            action_html = '<span class="row__muted-num mono">closed</span>'
        ci_rows_html.append(
            '<div class="row row--checkin" role="listitem"><div class="row__main">'
            f'<div class="row__dot-cell"><span class="dot {dot_cls}" aria-label="{esc(dot_lbl)}" title="{esc(dot_lbl)}"></span></div>'
            '<div style="min-width:0">'
            f'<div class="row__title">{esc(item["title"])}</div>'
            f'<div class="row__sub mono">{esc(counts_txt)}</div>'
            f'{notes_html}'
            '</div>'
            f'<div class="row__muted-num row__reply-count mono">{tot} {"reply" if tot == 1 else "replies"}</div>'
            f'<div class="row__actions">{action_html}</div>'
            '</div></div>'
        )
    return (
        '<details class="disclosure">'
        f'<summary class="disclosure__trigger"><span>check-ins ({len(items)})</span>{_ICON_CHEVRON_DOWN}</summary>'
        f'<div class="worklist" role="list">{"".join(ci_rows_html)}</div>'
        '</details>'
    )


def _render_vote_panel(
    con,
    pool: dict,
    rnd: dict | None,
    *,
    verified_recs: list[dict],
    verified_n: int | None = None,
    hidden: bool,
) -> str:
    pool_id = pool["id"]
    if verified_n is None:
        verified_n = len(verified_recs)
    hid = " hidden" if hidden else ""
    checkins_disclosure = _render_checkins_disclosure(con, pool_id)
    if not rnd:
        return (
            f'<section id="panel-vote" role="tabpanel" aria-label="Tick Vote"{hid}>'
            '<div class="work-head"><div class="work-head__summary">'
            '<span class="work-head__title">Tick round</span></div></div>'
            f'<div class="empty-canvas" role="status" aria-label="No open round">{_SUMI_STILL_LIFE}</div>'
            f'{checkins_disclosure}'
            '</section>'
        )

    props = core.eligible_proposals(con, rnd["id"])
    ballot_kind = rnd.get("ballot_kind", "points")
    status = rnd["status"]

    tick_counts = {p["id"]: 0 for p in props}
    voted_n = 0
    if ballot_kind == "ticks":
        valid_ballots = [
            b for b in tick_ballot.tick_ballots_of(con, rnd["id"])
            if tick_ballot._is_valid_tick_voter(con, rnd, b["member_id"])
        ]
        voted_n = len(valid_ballots)
        for b in valid_ballots:
            for pid in set(db.j(b["picks"], [])):
                if pid in tick_counts:
                    tick_counts[pid] += 1
    else:
        pts_ballots = core.ballots_of(con, rnd["id"])
        voted_n = len(pts_ballots)
        for b in pts_ballots:
            for pid, pts in db.j(b["points"], {}).items():
                if pid in tick_counts and int(pts or 0) > 0:
                    tick_counts[pid] += 1

    winner_plan = None
    amounts: dict[str, int] = {}
    if rnd.get("winner_plan_id"):
        winner_plan = db.row(con.execute("SELECT * FROM plans WHERE id=?", (rnd["winner_plan_id"],)).fetchone())
        if winner_plan:
            amounts = db.j(winner_plan.get("amounts"), {})

    denom = max(1, verified_n)
    prop_rows = []
    for p in props:
        cnt = tick_counts.get(p["id"], 0)
        pct = min(100, int(round((cnt / denom) * 100)))
        funded = int(amounts.get(p["id"], 0) or 0) > 0
        if winner_plan and status != "failed":
            dot_cls = "dot--ok" if funded else "dot--neutral"
            dot_lbl = "Funded" if funded else "Not funded"
        elif status == "failed":
            dot_cls = "dot--neutral"
            dot_lbl = "Not approved"
        else:
            dot_cls = "dot--ok" if cnt > 0 else "dot--neutral"
            dot_lbl = "Has votes" if cnt > 0 else "No votes yet"
        prop_rows.append(
            '<div class="row row--vote" role="listitem"><div class="row__main">'
            f'<div class="row__dot-cell"><span class="dot {dot_cls}" aria-label="{esc(dot_lbl)}" title="{esc(dot_lbl)}"></span></div>'
            f'<div class="row__title">{esc(p["title"])}</div>'
            f'<div class="tick-meter" aria-hidden="true"><div class="tick-meter__fill" style="width:{pct}%"></div></div>'
            f'<div class="row__muted-num">{cnt}/{verified_n}</div>'
            f'<div class="row__num">{esc(_inr(p["ideal_paise"]))}</div>'
            '</div></div>'
        )

    approval_note = ""
    if status == "proposals":
        can_open = len(props) > 0
        primary_action = (
            f'<form method="post" action="/c/{esc(pool_id)}/vote/open-ticks" style="margin:0">'
            f'<button type="submit" class="btn-primary" {"disabled" if not can_open else ""}>Open tick vote</button>'
            '</form>'
        )
    elif status == "ballots":
        lbl = "Close & count Equal Shares" if ballot_kind == "ticks" else "Close ballots → compute plans"
        primary_action = (
            f'<form method="post" action="/c/{esc(pool_id)}/advance" style="margin:0">'
            '<input type="hidden" name="step" value="compute">'
            '<input type="hidden" name="tab" value="vote">'
            f'<button type="submit" class="btn-primary">{esc(lbl)}</button>'
            '</form>'
        )
    elif status == "plans":
        primary_action = (
            f'<form method="post" action="/c/{esc(pool_id)}/advance" style="margin:0">'
            '<input type="hidden" name="step" value="winner">'
            '<input type="hidden" name="tab" value="vote">'
            '<button type="submit" class="btn-primary">Close ranking → pick winner</button>'
            '</form>'
        )
    elif status == "ratifying":
        tally_ok = False
        if rnd.get("winner_plan_id"):
            tally = core.ratification_tally(con, rnd["id"], rnd["winner_plan_id"])
            tally_ok = bool(tally.get("ok"))
            if tally.get("detail") is not None:
                shops_ok = sum(1 for d in tally["detail"].values() if d["ok"])
                approval_note = f"{shops_ok}/{len(tally['detail'])} shops approved"
            else:
                approval_note = f"{tally['approvals']}/{tally['eligible']} approved"
        disabled_attrs = ' disabled aria-disabled="true"' if not tally_ok else ""
        close_unapproved_html = ""
        if not tally_ok:
            close_unapproved_html = (
                '<details class="confirm-details">'
                '<summary class="btn-danger">Close, not approved</summary>'
                f'<form method="post" action="/c/{esc(pool_id)}/advance" class="confirm-details__form">'
                '<input type="hidden" name="step" value="close">'
                '<input type="hidden" name="tab" value="vote">'
                '<input type="hidden" name="expected_verdict" value="failed">'
                '<button type="submit" class="btn-danger">Confirm close</button>'
                '</form>'
                '</details>'
            )
        primary_action = (
            f'<form method="post" action="/c/{esc(pool_id)}/advance" style="margin:0">'
            '<input type="hidden" name="step" value="close">'
            '<input type="hidden" name="tab" value="vote">'
            '<input type="hidden" name="expected_verdict" value="ratified">'
            f'<button type="submit" class="btn-primary"{disabled_attrs}>Approve &amp; payout</button>'
            '</form>'
            f'{close_unapproved_html}'
        )
    else:
        status_label = "not approved" if status == "failed" else status
        primary_action = f'<span class="mono">{esc(status_label)}</span>'

    tally_html = ""
    if winner_plan and status in ("ratifying", "ratified", "paid"):
        budget = core.spendable_budget(con, rnd)
        winners_n = sum(1 for v in amounts.values() if int(v or 0) > 0)
        allocated = sum(int(v or 0) for v in amounts.values())
        receipts_html = []
        if ballot_kind == "ticks":
            valid_ballots = [
                b for b in tick_ballot.tick_ballots_of(con, rnd["id"])
                if tick_ballot._is_valid_tick_voter(con, rnd, b["member_id"])
            ]
            n_voters = max(1, len(valid_ballots))
            per_share = budget // n_voters
            prop_titles = {p["id"]: p["title"] for p in props}
            picks_by_member = {b["member_id"]: db.j(b["picks"], []) for b in valid_ballots}
            voter_by_node: dict[str, str] = {}
            for b in valid_ballots:
                via = core.node_in_tree(con, pool_id, b["member_id"])
                if via:
                    voter_by_node[via["id"]] = b["member_id"]
            rec_by_node = {r["node_id"]: r for r in verified_recs}
            verified_voters = []
            for k in core.children(con, pool_id):
                if core.is_unverified_child(con, k["id"]):
                    continue
                if k["id"] in rec_by_node:
                    verified_voters.append(rec_by_node[k["id"]])
                else:
                    coords = db.rows(
                        con.execute(
                            """SELECT m.* FROM members m JOIN memberships ms ON ms.member_id=m.id
                               WHERE ms.node_id=? AND ms.role IN ('coordinator','treasurer') AND ms.status='active'
                               ORDER BY CASE ms.role WHEN 'coordinator' THEN 0 ELSE 1 END, ms.joined_at, m.id""",
                            (k["id"],),
                        ).fetchall()
                    )
                    verified_voters.append({"node_id": k["id"], "node": k, "member": coords[0] if coords else None})
            for rec in verified_voters:
                nid = rec["node_id"]
                mid = voter_by_node.get(nid) or (rec.get("member") or {}).get("id")
                if mid and picks_by_member.get(mid):
                    r_map = core.receipt_for(con, rnd["id"], mid, rnd["winner_plan_id"])
                    used = sum(int(v or 0) for v in r_map.values())
                    rem = max(0, per_share - used)
                    if r_map and used > 0:
                        parts = [
                            f"{prop_titles.get(pid, pid)} ({tick_ballot._fmt_paise(amt)})"
                            for pid, amt in sorted(r_map.items(), key=lambda kv: (-kv[1], kv[0]))
                            if amt > 0
                        ]
                        r_line = " · ".join(parts)
                    else:
                        r_line = "Ticked ideas not funded"
                else:
                    used, rem, r_line = 0, per_share, "Did not tick"
                receipts_html.append(
                    '<div class="row row--receipt" role="listitem"><div class="row__main">'
                    '<div class="row__dot-cell"><span class="dot dot--ok" aria-label="Receipt"></span></div>'
                    f'<div class="row__title">{esc(rec["node"]["name"])}</div>'
                    f'<div class="row__sub" title="{esc(r_line)}">{esc(r_line)}</div>'
                    f'<div class="row__muted-num">-{esc(_inr(used))}</div>'
                    f'<div class="row__num">{esc(_inr(rem))}</div>'
                    '</div></div>'
                )
        else:
            plans_list = core.plans_of(con, rnd["id"])
            for pl in plans_list:
                pl_alloc = sum(int(v or 0) for v in db.j(pl.get("amounts"), {}).values())
                receipts_html.append(
                    '<div class="row row--summary" role="listitem"><div class="row__main">'
                    f'<div class="row__dot-cell"><span class="dot {"dot--ok" if pl["id"] == rnd["winner_plan_id"] else "dot--neutral"}"></span></div>'
                    f'<div class="row__title">{esc(pl["rule"])}</div>'
                    f'<div class="row__num">{esc(_inr(pl_alloc))}</div>'
                    '</div></div>'
                )
        tally_right = "" if approval_note else f"<span>{esc(status)}</span>"
        tally_html = (
            '<div class="tally-section">'
            '<div class="tally-head">'
            f'<span><span class="tally-head__title">Equal Shares</span>{winners_n} winners · {esc(_inr(allocated))} / {esc(_inr(budget))}</span>'
            f'{tally_right}'
            '</div>'
            f'<div class="worklist" role="list">{"".join(receipts_html)}</div>'
            '</div>'
        )

    if prop_rows:
        props_block = f'<div class="worklist" role="list">{"".join(prop_rows)}</div>'
    elif tally_html:
        props_block = '<p class="empty-note" role="status">No eligible proposals yet.</p>'
    else:
        props_block = f'<div class="empty-canvas" role="status" aria-label="No eligible proposals yet">{_SUMI_STILL_LIFE}</div>'

    return (
        f'<section id="panel-vote" role="tabpanel" aria-label="Tick Vote"{hid}>'
        '<div class="work-head">'
        '<div class="work-head__summary">'
        '<span class="work-head__title">Tick round</span>'
        f'<span class="metric-pair"><span class="dot {"dot--ok" if voted_n > 0 else "dot--neutral"}" aria-label="Voted"></span><span>{voted_n}/{verified_n} voted</span></span>'
        + (f'<span class="metric-pair"><span>{esc(approval_note)}</span></span>' if approval_note else '')
        + '</div>'
        f'<div class="work-head__actions">{primary_action}</div>'
        '</div>'
        f'{props_block}'
        f'{tally_html}'
        f'{checkins_disclosure}'
        '</section>'
    )


def _render_shops_panel(
    con,
    pool: dict,
    *,
    base: str,
    bot_username: str,
    places_map: dict,
    apps: list[dict],
    hidden: bool,
) -> str:
    pool_id = pool["id"]
    pend_all = db.rows(
        con.execute(
            """SELECT m.id, m.display, m.verified_by, ms.status
               FROM memberships ms JOIN members m ON m.id = ms.member_id
               WHERE ms.node_id = ? ORDER BY ms.status, ms.joined_at""",
            (pool_id,),
        ).fetchall()
    )
    pend_only = [p for p in pend_all if p["status"] == "pending"]
    members_strip = ""
    if pend_only:
        m_rows = "".join(
            '<div class="row row--shop" role="listitem"><div class="row__main">'
            '<div class="row__dot-cell"><span class="dot dot--warn" aria-label="Pending member"></span></div>'
            f'<div class="row__title">{esc(p["display"] or p["id"][:8])}</div>'
            f'<div class="row__sub row__need">{esc(p["verified_by"])}</div>'
            '<div class="row__muted-num row__team">1</div>'
            '<div class="row__actions">'
            f'<form method="post" action="/c/{esc(pool_id)}/approve-member">'
            f'<input type="hidden" name="member_id" value="{esc(p["id"])}">'
            '<input type="hidden" name="tab" value="shops">'
            '<button type="submit" class="btn-ghost">Approve</button></form>'
            '</div></div></div>'
            for p in pend_only
        )
        members_strip = (
            '<div class="members-strip">'
            '<div class="section-kicker">Members</div>'
            f'<div class="worklist" role="list">{m_rows}</div>'
            '</div>'
        )

    verified_n = sum(1 for a in apps if a["status"] == "verified")
    pending_n = len(apps) - verified_n

    shop_rows = []
    for a in apps:
        link = f"{base}/j/{a['token']}"
        if os.environ.get("PB_WA_NUMBER"):
            from . import whatsapp
            link = whatsapp.join_link(a["token"])
        msg = f"Hi {a['applicant']}, welcome to {pool['name']}. Open this to join as {a['business']}: {link}"
        wa_call = (
            f'<a href="https://wa.me/{esc(a["phone"])}" class="btn-quiet btn-icon-only" '
            f'target="_blank" rel="noopener" aria-label="WhatsApp {esc(a["business"])}">{_ICON_MESSAGE}</a>'
        )
        if a["status"] == "verified":
            dot_cls, dot_lbl = "dot--ok", "verified"
            act = wa_call
        elif a["status"] == "joined":
            dot_cls, dot_lbl = "dot--warn", "joined"
            act = (
                f'<form method="post" action="/c/{esc(pool_id)}/verify">'
                f'<input type="hidden" name="application_id" value="{esc(a["id"])}">'
                '<input type="hidden" name="tab" value="shops">'
                '<button type="submit" class="btn-ghost">Verify</button></form>'
                f'{wa_call}'
            )
        else:
            dot_cls, dot_lbl = "dot--neutral", "registered"
            act = (
                f'<a href="https://wa.me/{esc(a["phone"])}?text={esc(urllib.parse.quote(msg))}" '
                'class="btn-ghost">Send card</a>'
            )

        where = " · ".join(
            x for x in (
                (places_map.get(a["place_id"]) or {}).get("name", "") if a.get("place_id") else "",
                a.get("pin") or "",
                a.get("address") or "",
            ) if x
        )
        sub_parts = [x for x in (where or a.get("about") or "", a.get("need") or "", a.get("applicant") or "") if x]
        shop_rows.append(
            '<div class="row row--shop" role="listitem"><div class="row__main">'
            f'<div class="row__dot-cell"><span class="dot {dot_cls}" aria-label="{esc(dot_lbl)}" title="{esc(dot_lbl)}"></span></div>'
            f'<div class="row__title">{esc(a["business"])}</div>'
            f'<div class="row__sub row__need">{esc(" · ".join(sub_parts))}</div>'
            f'<div class="row__muted-num row__team">{esc(a.get("team_size") or "")}</div>'
            f'<div class="row__actions">{act}</div>'
            '</div></div>'
        )

    if shop_rows:
        shops_list = f'<div class="worklist" role="list">{"".join(shop_rows)}</div>'
    elif pend_only:
        shops_list = '<p class="empty-note" role="status">No registered businesses yet.</p>'
    else:
        shops_list = f'<div class="empty-canvas" role="status" aria-label="No registered businesses yet">{_SUMI_STILL_LIFE}</div>'

    tok = core.mint_token(con, "join", node_id=pool_id, ttl=core.TOKEN_TTL_JOIN)
    join_url = f"{base}/j/{tok}"
    extra_links = []
    if bot_username:
        extra_links.append(f'<code class="mono">https://t.me/{esc(bot_username)}?start=j_{esc(tok)}</code>')
    if os.environ.get("PB_WA_NUMBER"):
        from . import whatsapp
        extra_links.append(
            f'<code class="mono">{esc(whatsapp.join_link(tok))}</code> '
            f'<a href="/j/{esc(tok)}/poster.png?via=wa" class="btn-ghost">Poster</a>'
        )
    join_disclosure = (
        '<details class="disclosure">'
        f'<summary class="disclosure__trigger"><span>join link</span>{_ICON_CHEVRON_DOWN}</summary>'
        '<div class="disclosure__body">'
        f'<code class="mono">{esc(join_url)}</code>'
        f'<div class="row__actions">{"".join(extra_links)}<a href="/apply/{esc(pool_id)}" class="btn-ghost">Apply form</a></div>'
        '</div></details>'
    )

    hid = " hidden" if hidden else ""
    return (
        f'<section id="panel-shops" role="tabpanel" aria-label="Registered businesses"{hid}>'
        f'{members_strip}'
        '<div class="work-head">'
        '<div class="work-head__summary">'
        f'<span class="work-head__title">{verified_n}/{len(apps)}</span>'
        f'<span class="metric-pair"><span class="dot dot--ok" aria-label="Verified"></span><span>{verified_n}</span></span>'
        f'<span class="metric-pair"><span class="dot dot--warn" aria-label="Pending"></span><span>{pending_n}</span></span>'
        '</div>'
        '<div class="work-head__actions">'
        f'<a href="/c/{esc(pool_id)}/applications.csv" class="btn-ghost" aria-label="Download CSV">CSV</a>'
        f'<a href="/c/{esc(pool_id)}/work.json" class="btn-ghost" aria-label="Download working data">Working data</a>'
        '</div>'
        '</div>'
        f'{shops_list}'
        f'{join_disclosure}'
        '</section>'
    )


def render_pool_console(
    con,
    pool: dict,
    *,
    base: str,
    bot_username: str,
    places_map: dict,
    query_params: Any,
) -> str:
    """Render full HTML document for a root pool's Coordinator Console."""
    pool_id = pool["id"]
    raw_tab = (query_params.get("tab") or "").strip().lower()
    tab_explicit = raw_tab in ("broadcast", "drafts", "vote", "shops")
    active_tab = raw_tab if tab_explicit else "broadcast"
    theme = (query_params.get("theme") or "").strip().lower()
    theme_attr = f' data-theme="{esc(theme)}"' if theme in ("day", "night") else ""

    campaign, template = _default_campaign_and_template(
        con, pool_id, query_params.get("campaign"), query_params.get("template")
    )
    preview_open = (query_params.get("preview") == "1")
    selected_draft_id = (query_params.get("draft") or "").strip() or None

    rnd = core.current_round(con, pool_id)
    apps = core.applications_of(con, pool_id)
    verified_recs = broadcast.recipients(con, pool_id, verified_only=True)

    kids = core.children(con, pool_id)
    total_shops = len(apps) if apps else len(kids)
    verified_n = (
        sum(1 for a in apps if a["status"] == "verified")
        if apps
        else sum(1 for k in kids if not core.is_unverified_child(con, k["id"]))
    )

    verified_ids = {rec["node_id"] for rec in verified_recs}
    bc_rows = db.rows(
        con.execute(
            """SELECT b.node_id, b.status FROM broadcast_log b
               JOIN nodes n ON n.id = b.node_id
               WHERE n.parent_id = ? AND b.campaign = ?""",
            (pool_id, campaign),
        ).fetchall()
    )
    verified_bc_rows = [r for r in bc_rows if r["node_id"] in verified_ids]
    sent_n = sum(1 for r in verified_bc_rows if r["status"] == "sent")
    failed_n = sum(1 for r in verified_bc_rows if r["status"] == "failed")
    nc_n = sum(1 for r in verified_bc_rows if r["status"] in ("unknown", "sending"))
    if failed_n > 0:
        strip_dot_cls, strip_dot_lbl = "dot--err", f"{failed_n} failed"
    elif nc_n > 0:
        strip_dot_cls, strip_dot_lbl = "dot--warn", f"{nc_n} needs check"
    else:
        strip_dot_cls, strip_dot_lbl = "dot--ok", "healthy"

    drafts_all = [d for d in agent_drafting.list_drafts(con, rnd["id"]) if d["status"] != "withdrawn"] if rnd else []
    drafts_n = len(drafts_all)

    voted_n = 0
    if rnd:
        if rnd.get("ballot_kind") == "ticks":
            voted_n = sum(
                1 for b in tick_ballot.tick_ballots_of(con, rnd["id"])
                if tick_ballot._is_valid_tick_voter(con, rnd, b["member_id"])
            )
        else:
            voted_n = len(core.ballots_of(con, rnd["id"]))

    budget_paise = 0
    if rnd:
        sp = core.spendable_budget(con, rnd)
        budget_paise = sp if sp > 0 else rnd["budget_paise"]

    notice_parts = []
    if query_params.get("notice") == "broadcast_sent":
        notice_parts.append(
            f"Broadcast finished: {sent_n} sent, "
            f"{failed_n} failed, "
            f"{nc_n} needs check."
        )
    elif query_params.get("resolved"):
        notice_parts.append(f'Updated broadcast row ({esc(query_params.get("resolved"))}).')
    elif query_params.get("saved") == "1":
        notice_parts.append("Draft saved; leader consent cleared for re-approval.")
    elif query_params.get("approved_draft") == "1":
        notice_parts.append("Draft promoted to ballot.")
    elif query_params.get("synthesized") is not None:
        notice_parts.append(f'Drafted {esc(query_params.get("synthesized"))} new idea(s).')
    elif query_params.get("notice") == "stage_changed":
        notice_parts.append("Stage already changed; no action taken.")

    notice_html = (
        f'<div class="notice-strip" role="status"><span class="dot dot--ok"></span><span>{" ".join(notice_parts)}</span></div>'
        if notice_parts
        else ""
    )

    stage_strip = (
        '<header class="stage-strip" aria-label="Pool summary">'
        '<div class="stage-strip__line">'
        f'<span class="dot {strip_dot_cls}" aria-label="{esc(strip_dot_lbl)}"></span>'
        f'<span class="stage-strip__title">{esc(pool["name"])}</span>'
        '<span class="stage-strip__sep" aria-hidden="true">·</span>'
        f'<span>{esc(_inr(budget_paise))}</span>'
        '<span class="stage-strip__sep" aria-hidden="true">·</span>'
        f'<span class="stage-strip__metric">{verified_n}/{total_shops} verified</span>'
        '<span class="stage-strip__sep" aria-hidden="true">·</span>'
        f'<span class="stage-strip__metric">{sent_n}/{len(verified_recs)} sent</span>'
        '<span class="stage-strip__sep" aria-hidden="true">·</span>'
        f'<span class="stage-strip__metric">{drafts_n} {"draft" if drafts_n == 1 else "drafts"}</span>'
        '<span class="stage-strip__sep" aria-hidden="true">·</span>'
        f'<span class="stage-strip__metric">{voted_n}/{verified_n} voted</span>'
        '</div></header>'
    )

    tabs = [
        ("broadcast", "BROADCAST", ""),
        ("drafts", "DRAFTS", str(drafts_n)),
        ("vote", "VOTE", ""),
        ("shops", "SHOPS", str(total_shops)),
    ]
    theme_q = f"&theme={esc(theme)}" if theme in ("day", "night") else ""
    tab_links = "".join(
        f'<a href="/c/{esc(pool_id)}?tab={t_id}{theme_q}" class="tab-btn" role="tab" '
        f'aria-selected="{"true" if active_tab == t_id else "false"}">'
        f'<span>{t_lbl}</span>'
        + (f'<span class="tab-count">{t_cnt}</span>' if t_cnt else "")
        + "</a>"
        for t_id, t_lbl, t_cnt in tabs
    )
    tab_rail = f'<nav class="tab-rail" aria-label="Console sections"><div class="tab-list" role="tablist">{tab_links}</div></nav>'

    # When ?tab= is explicit, render ONLY the requested panel so e.g. ?tab=broadcast never contains unverified shops.
    # When ?tab= is omitted (e.g. /c/commons), keep broadcast visible and legacy-checked panels hidden in DOM for parity.
    panels = []
    if not tab_explicit or active_tab == "broadcast":
        panels.append(
            _render_broadcast_panel(
                con, pool, campaign=campaign, template=template,
                preview_open=preview_open, verified_recs=verified_recs,
                hidden=(active_tab != "broadcast"),
            )
        )
    if not tab_explicit or active_tab == "drafts":
        panels.append(
            _render_drafts_panel(
                con, pool, rnd, selected_draft_id=selected_draft_id,
                hidden=(active_tab != "drafts"),
            )
        )
    if not tab_explicit or active_tab == "vote":
        panels.append(
            _render_vote_panel(
                con, pool, rnd, verified_recs=verified_recs, verified_n=verified_n,
                hidden=(active_tab != "vote"),
            )
        )
    if not tab_explicit or active_tab == "shops":
        panels.append(
            _render_shops_panel(
                con, pool, base=base, bot_username=bot_username,
                places_map=places_map, apps=apps,
                hidden=(active_tab != "shops"),
            )
        )

    fonts = (
        '<link rel="preconnect" href="https://fonts.googleapis.com">'
        '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
        '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500&family=Inter:wght@400;500;600&family=Newsreader:ital,opsz,wght@0,6..72,400;0,6..72,500;1,6..72,400&display=swap">'
    )
    script = (
        "<script>"
        "document.querySelectorAll('textarea.textarea').forEach(function(ta){"
        "var floor=ta.classList.contains('textarea--compact')?44:92;"
        "var fit=function(){ta.style.height='auto';ta.style.height=Math.max(ta.scrollHeight,floor)+'px';};"
        "fit();ta.addEventListener('input',fit);});"
        "document.querySelectorAll('details.row--draft').forEach(function(det){"
        "det.addEventListener('toggle',function(){if(det.open){document.querySelectorAll('details.row--draft').forEach(function(o){if(o!==det)o.open=false;});}});"
        "var btn=det.querySelector('button[formaction*=\"/drafts/approve\"]');"
        "if(btn){det.querySelectorAll('input,textarea').forEach(function(el){el.addEventListener('input',function(){btn.disabled=true;});});}"
        "});"
        "</script>"
    )
    return (
        f'<!doctype html><html lang="en"{theme_attr}><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{esc(pool["name"])} — /c/{esc(pool_id)}</title>'
        '<link rel="icon" type="image/svg+xml" href="/favicon.svg">'
        f'{fonts}<style>{ADMIN_CSS}</style></head>'
        f'<body><div class="app-frame"><main class="app-shell">{stage_strip}{tab_rail}{notice_html}{"".join(panels)}</main></div>{script}</body></html>'
    )
