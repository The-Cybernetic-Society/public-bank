"""
Answer the experiments' prompt files through the API, one forecast per call, on the model the service would use.

The first runs of madeup.py and forecastbench.py were answered by Claude sessions reading a whole file each, on a model
that was configured but not recorded. This does it the way the service does: every prompt is its own call with nothing
else in view, made exactly as `publicbank.interview._call` makes it, and the model that actually served each call is
written down with its token counts. It costs money (the API key's account is billed), so it does nothing without --go.

    python experiments/forecasting/api_run.py OUT                 # dry run: counts the calls and estimates the cost
    ANTHROPIC_API_KEY=... python experiments/forecasting/api_run.py OUT --go [--model claude-opus-5-5] [--only north-full]

OUT is a folder made by `madeup.py prompts` or `forecastbench.py prepare`. Answers go to OUT/answers/ under the names
the score commands expect; OUT/calls.jsonl gets one line per call (file, key, model asked, model served, tokens, ms).
A ForecastBench chunk of sixty questions is sent as sixty calls. Calls already in calls.jsonl are not made again.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))
PRICE = {"claude-opus-5-5": (4.0, 20.0)}      # dollars per million tokens in, out (platform.claude.com, 1 Jan 2027)
GUESS_OUT = {"madeup": 2500, "forecastbench": 600}      # output tokens a call is likely to use, thinking included: a guess until calls.jsonl says


def jobs(out: str, only: str | None) -> list[dict]:
    """Every call to make: (answer file, key, system, user, max_tokens)."""
    js = []
    for name in sorted(os.listdir(os.path.join(out, "prompts"))):
        if only and only not in name:
            continue
        d = json.load(open(os.path.join(out, "prompts", name)))
        if isinstance(d, list):                                   # madeup: a list of {"key", "system", "user"}
            js += [{"file": name, "key": e["key"], "system": e["system"], "user": e["user"], "max": 4000, "kind": "madeup"} for e in d]
        else:                                                     # forecastbench: one system text, many questions, one call each
            js += [{"file": name, "key": q["id"], "system": d["system"], "user": json.dumps([q], ensure_ascii=False), "max": 1000, "kind": "forecastbench"} for q in d["questions"]]
    return js


def call(model: str, j: dict) -> dict:
    import anthropic
    from publicbank import interview
    t0 = time.time()
    r = anthropic.Anthropic().beta.messages.create(model=model, max_tokens=j["max"], betas=["server-side-fallback-2026-07-01"], fallbacks="default",
                                                   output_config={"effort": "low"}, system=j["system"], messages=[{"role": "user", "content": j["user"]}])
    text = "".join(b.text for b in r.content if b.type == "text")
    obj = interview._parse(text)
    return {"file": j["file"], "key": j["key"], "asked": model, "served": r.model, "tokens_in": r.usage.input_tokens, "tokens_out": r.usage.output_tokens,
            "ms": int((time.time() - t0) * 1000), "stop": r.stop_reason, "answer": obj.get(j["key"]) if j["kind"] == "forecastbench" else obj}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out"); ap.add_argument("--go", action="store_true"); ap.add_argument("--model", default="claude-opus-5-5")
    ap.add_argument("--only"); ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args()
    js = jobs(a.out, a.only)
    log = os.path.join(a.out, "calls.jsonl")
    done = {(d["file"], d["key"]): d for d in map(json.loads, open(log))} if os.path.exists(log) else {}
    todo = [j for j in js if (j["file"], j["key"]) not in done]
    pin, pout = PRICE.get(a.model, max(PRICE.values()))
    est = sum((len(j["system"]) + len(j["user"])) / 3.5 * pin + GUESS_OUT[j["kind"]] * pout for j in todo) / 1e6
    print(f"{len(js)} calls in all, {len(todo)} still to make on {a.model}; about ${est:.2f} at ${pin}/${pout} per million tokens (output is a guess: could be half or double)")
    if not a.go:
        print("dry run: nothing was sent. Add --go to make the calls."); return
    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("ANTHROPIC_API_KEY is not set")
    with ThreadPoolExecutor(a.workers) as ex, open(log, "a") as f:
        for j, fut in [(j, ex.submit(call, a.model, j)) for j in todo]:
            try:
                d = fut.result()
            except Exception as e:                                # a failed call is simply missing: run again to retry it
                print("failed", j["file"], j["key"], type(e).__name__, str(e)[:120]); continue
            f.write(json.dumps(d, ensure_ascii=False) + "\n"); f.flush(); done[(d["file"], d["key"])] = d
    os.makedirs(os.path.join(a.out, "answers"), exist_ok=True)
    for name in {j["file"] for j in js}:
        ans = {k: d["answer"] for (fl, k), d in done.items() if fl == name and d["answer"] is not None}
        json.dump(ans, open(os.path.join(a.out, "answers", name), "w"), ensure_ascii=False)
    served: dict[str, int] = {}
    for d in done.values():
        served[d["served"]] = served.get(d["served"], 0) + 1
    spent = sum(d["tokens_in"] * pin + d["tokens_out"] * pout for d in done.values()) / 1e6
    print(f"{len(done)} calls on record; served by {served}; about ${spent:.2f} at list price")


if __name__ == "__main__":
    main()
