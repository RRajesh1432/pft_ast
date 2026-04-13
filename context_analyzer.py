"""
context_analyzer.py  — LLM-Powered False Alarm Reduction  (Idea 2)
====================================================================
Uses Claude API to analyse the pattern of recent detections and
decide whether a new threat is genuine or a false positive.

Why this matters
----------------
A single "gunshot" score of 0.78 at midnight during New Year's Eve
should be treated very differently from the same score at 3am in a
quiet office building. The AST model sees every clip in isolation —
it has no memory of what happened 30 seconds ago.

This module gives the system that memory. It looks at the last N
detections (labels, scores, timestamps, sources) and asks Claude:
"Given this pattern, is the latest alert a genuine threat?"

Output fields
-------------
  genuine       bool    — LLM verdict: real threat or false positive
  confidence    float   — 0.0-1.0 how confident the LLM is
  reasoning     str     — 1-2 sentence plain-English explanation
  pattern_label str     — e.g. "isolated event", "escalating pattern",
                          "probable false positive", "confirmed series"
  action        str     — "ALERT", "MONITOR", "DISMISS"
"""

import os, json, time, threading
import urllib.request, urllib.error

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
ANTHROPIC_URL     = "https://api.anthropic.com/v1/messages"
MODEL             = "claude-haiku-4-5-20251001"   # fast + cheap for this task
CONTEXT_WINDOW    = 10   # how many recent detections to include
TIMEOUT_SECS      = 12   # don't block the request longer than this

# Simple in-memory cache: avoid re-analyzing identical recent history
_cache      = {}
_cache_lock = threading.Lock()
CACHE_TTL   = 30   # seconds


def _cache_key(detections):
    return str([(d.get("top_class"), d.get("score"), d.get("time")) for d in detections])


def _call_claude(prompt: str) -> dict:
    """POST to Anthropic API, return parsed JSON from model response."""
    if not ANTHROPIC_API_KEY:
        return _fallback("ANTHROPIC_API_KEY not set")

    body = json.dumps({
        "model":      MODEL,
        "max_tokens": 300,
        "system": (
            "You are an acoustic threat analysis assistant. "
            "You receive a short history of audio classifications and must decide "
            "if the latest detection is a genuine threat or a false positive. "
            "Always respond with valid JSON only — no markdown, no preamble."
        ),
        "messages": [{"role": "user", "content": prompt}],
    }).encode()

    req = urllib.request.Request(
        ANTHROPIC_URL,
        data=body,
        headers={
            "Content-Type":      "application/json",
            "x-api-key":         ANTHROPIC_API_KEY,
            "anthropic-version": "2023-06-01",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECS) as resp:
            data     = json.loads(resp.read())
            raw_text = data["content"][0]["text"].strip()
            # Strip accidental markdown fences
            if raw_text.startswith("```"):
                raw_text = raw_text.split("```")[1]
                if raw_text.startswith("json"):
                    raw_text = raw_text[4:]
            return json.loads(raw_text)
    except urllib.error.HTTPError as e:
        return _fallback(f"HTTP {e.code}")
    except Exception as e:
        return _fallback(str(e))


def _fallback(reason: str) -> dict:
    return {
        "genuine":       None,
        "confidence":    0.0,
        "reasoning":     f"Context analysis unavailable: {reason}",
        "pattern_label": "unknown",
        "action":        "MONITOR",
        "error":         reason,
    }


def _build_prompt(recent: list, latest: dict) -> str:
    history_lines = []
    for d in recent:
        flag = "THREAT" if d.get("threat") else "safe"
        history_lines.append(
            f"  [{d.get('date','')} {d.get('time','')}] "
            f"{flag} | {d.get('top_class','?')} | "
            f"score={float(d.get('score',0)):.2f} | source={d.get('source','?')}"
        )
    history_str = "\n".join(history_lines) if history_lines else "  (no prior history)"

    latest_flag = "THREAT" if latest.get("threat_detected") else "safe"
    latest_line = (
        f"[{latest.get('date','')} {latest.get('time','')}] "
        f"{latest_flag} | {latest.get('top_class','?')} | "
        f"score={float(latest.get('threat_score',0)):.2f} | "
        f"source={latest.get('source','?')}"
    )

    return f"""Recent detection history (oldest first):
{history_str}

NEW detection to evaluate:
  {latest_line}

Analyse the pattern and respond ONLY with this JSON:
{{
  "genuine": true or false,
  "confidence": 0.0 to 1.0,
  "reasoning": "one or two sentences explaining your verdict",
  "pattern_label": "one of: isolated_event | escalating_pattern | probable_false_positive | confirmed_series | environmental_noise | unknown",
  "action": "one of: ALERT | MONITOR | DISMISS"
}}

Consider: time of day, frequency of detections, whether the same class repeats,
score trend, and whether this matches a known false-positive pattern
(e.g. fireworks detected as gunshots, doors slamming as explosions)."""


def analyse(recent_detections: list, latest_result: dict) -> dict:
    """
    Main entry point.

    Parameters
    ----------
    recent_detections : list of dicts from DB (last CONTEXT_WINDOW rows)
    latest_result     : dict — the just-completed prediction result

    Returns
    -------
    dict with keys: genuine, confidence, reasoning, pattern_label, action
    """
    # Add top_class to latest for the prompt
    top_class = (latest_result.get("all_sounds") or [{}])[0].get("label", "unknown")
    latest_for_prompt = {**latest_result, "top_class": top_class}

    # Check cache
    key = _cache_key(recent_detections[-CONTEXT_WINDOW:])
    with _cache_lock:
        cached = _cache.get(key)
        if cached and (time.time() - cached["_ts"]) < CACHE_TTL:
            return {k: v for k, v in cached.items() if k != "_ts"}

    prompt = _build_prompt(
        recent_detections[-CONTEXT_WINDOW:],
        latest_for_prompt,
    )
    verdict = _call_claude(prompt)

    # Store in cache
    with _cache_lock:
        _cache[key] = {**verdict, "_ts": time.time()}
        # Trim cache if too large
        if len(_cache) > 100:
            oldest = sorted(_cache.items(), key=lambda x: x[1].get("_ts", 0))
            for k, _ in oldest[:20]:
                del _cache[k]

    return verdict
