"""
PFT-AST Backend v4.2
====================
- NO eventlet anywhere
- Flask-SocketIO with async_mode="threading"  
- Server binds port 7860 FIRST → HuggingFace health-check passes immediately
- AST model loads in a background thread after startup
- Frontend polls /api/status to know when model is ready
"""

import os
import json
import sqlite3
import threading
import traceback
import tempfile
from datetime import datetime

from flask import Flask, request, jsonify
from flask_cors import CORS
from flask_socketio import SocketIO, emit
import hashlib

# ── In-memory audio cache (SHA-256 hash → result payload) ────────────────────
# Same audio file submitted again → instant result, no inference
_audio_cache      = {}
_audio_cache_lock = threading.Lock()

def _file_hash(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()

def _cache_get(h):
    with _audio_cache_lock:
        return _audio_cache.get(h)

def _cache_set(h, payload):
    with _audio_cache_lock:
        _audio_cache[h] = payload
        if len(_audio_cache) > 50:  # keep max 50 entries
            del _audio_cache[next(iter(_audio_cache))]


# ── App setup ─────────────────────────────────────────────────────────────────

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "pft-ast-secret")

CORS(app, resources={r"/*": {"origins": "*"}})

socketio = SocketIO(
    app,
    cors_allowed_origins="*",
    async_mode="threading",   # <-- threading only, NO eventlet
    logger=False,
    engineio_logger=False,
)

# ── Paths ──────────────────────────────────────────────────────────────────────

BASE = os.path.dirname(os.path.abspath(__file__))
# Use DATA_DIR env var (set in Dockerfile) or fall back to app/data
DATA = os.environ.get("DATA_DIR", os.path.join(BASE, "data"))
try:
    os.makedirs(DATA, exist_ok=True)
except OSError as e:
    # Fallback to /tmp if the data dir can't be created (permissions issue)
    print(f"[WARNING] Cannot create {DATA}: {e} — falling back to /tmp/pft_data")
    DATA = "/tmp/pft_data"
    os.makedirs(DATA, exist_ok=True)

DB   = os.path.join(DATA, "analyses.db")
SUBS = os.path.join(DATA, "subs.json")
KEYS = os.path.join(DATA, "vapid.json")

# ── Model state ────────────────────────────────────────────────────────────────

MODEL_READY = False
MODEL_ERROR = None


def load_model_in_background():
    global MODEL_READY, MODEL_ERROR
    try:
        print("[model] Downloading / loading AST model …")
        from model_loader import get_model
        get_model()
        MODEL_READY = True
        print("[model] ✓ Ready")
        socketio.emit("model_status", {"ready": True, "error": None})
    except Exception as exc:
        MODEL_ERROR = str(exc)
        print(f"[model] ✗ Failed: {exc}")
        traceback.print_exc()


# ── Database ───────────────────────────────────────────────────────────────────

_db_lock = threading.Lock()


def get_db():
    conn = sqlite3.connect(DB, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with _db_lock:
        conn = get_db()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS analyses (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                score       REAL    NOT NULL,
                risk        TEXT    NOT NULL,
                threat      INTEGER NOT NULL,
                top_class   TEXT,
                source      TEXT    DEFAULT 'upload',
                duration    REAL,
                sample_rate INTEGER,
                date        TEXT,
                time        TEXT,
                device_id   TEXT,
                location    TEXT,
                full_result TEXT,
                created_at  TEXT    DEFAULT (datetime('now'))
            )
        """)
        # Migrate existing DB — add columns if missing
        for col, defn in [("device_id","TEXT"), ("location","TEXT"), ("full_result","TEXT")]:
            try:
                conn.execute(f"ALTER TABLE analyses ADD COLUMN {col} {defn}")
            except Exception:
                pass
        conn.commit()
        conn.close()


def db_insert(row):
    with _db_lock:
        conn = get_db()
        cur = conn.execute(
            "INSERT INTO analyses"
            " (score,risk,threat,top_class,source,duration,sample_rate,date,time,device_id,location,full_result)"
            " VALUES (:score,:risk,:threat,:top_class,:source,:duration,:sample_rate,:date,:time,:device_id,:location,:full_result)",
            row,
        )
        rid = cur.lastrowid
        conn.commit()
        conn.close()
    return rid


def db_query(sql, params=()):
    conn = get_db()
    rows = conn.execute(sql, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def db_stats():
    row = db_query(
        "SELECT COUNT(*) t, SUM(threat) thr, AVG(score) avg FROM analyses"
    )[0]
    total   = row["t"]   or 0
    threats = int(row["thr"] or 0)
    return {
        "total":       total,
        "threats":     threats,
        "safe":        total - threats,
        "avg_score":   round(row["avg"] or 0, 4),
        "threat_rate": round(threats / total * 100, 1) if total else 0,
    }


# ── VAPID ──────────────────────────────────────────────────────────────────────

VAPID_PUB   = None
VAPID_PRIV  = None
VAPID_EMAIL = os.environ.get("VAPID_EMAIL", "mailto:admin@pft-ast.app")


def init_vapid():
    global VAPID_PUB, VAPID_PRIV
    VAPID_PUB  = os.environ.get("VAPID_PUBLIC_KEY")
    VAPID_PRIV = os.environ.get("VAPID_PRIVATE_KEY")
    if VAPID_PUB and VAPID_PRIV:
        return
    if os.path.exists(KEYS):
        try:
            k = json.load(open(KEYS))
            VAPID_PUB, VAPID_PRIV = k["public"], k["private"]
            return
        except Exception:
            pass
    try:
        from py_vapid import Vapid
        import base64
        from cryptography.hazmat.primitives.serialization import (
            Encoding, PublicFormat, PrivateFormat, NoEncryption,
        )
        v = Vapid()
        v.generate_keys()
        raw        = v.public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
        VAPID_PUB  = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
        VAPID_PRIV = v.private_key.private_bytes(
            Encoding.PEM, PrivateFormat.TraditionalOpenSSL, NoEncryption()
        ).decode()
        json.dump({"public": VAPID_PUB, "private": VAPID_PRIV}, open(KEYS, "w"), indent=2)
        print("[vapid] Generated new keys")
    except Exception as exc:
        print(f"[vapid] Skipped (optional): {exc}")


# ══════════════════════════════════════════════════════════════════════════════
# ntfy.sh — REAL-TIME PHONE NOTIFICATIONS (works when screen OFF, app closed)
# Install ntfy app → subscribe to your topic → instant alerts like WhatsApp
# Set NTFY_TOPIC env var in HuggingFace Settings, or via /api/ntfy-config
# ══════════════════════════════════════════════════════════════════════════════
NTFY_SERVER      = "https://ntfy.sh"
NTFY_TOPIC       = os.environ.get("NTFY_TOPIC", "")
NTFY_CONFIG_FILE = os.path.join(DATA, "ntfy_config.json")
FRONTEND_URL     = os.environ.get("FRONTEND_URL", "http://localhost:3000")

def load_ntfy_config():
    global NTFY_TOPIC
    if NTFY_TOPIC:
        return NTFY_TOPIC
    try:
        if os.path.exists(NTFY_CONFIG_FILE):
            cfg = json.load(open(NTFY_CONFIG_FILE))
            NTFY_TOPIC = cfg.get("topic", "")
    except Exception:
        pass
    return NTFY_TOPIC

def save_ntfy_config(topic):
    global NTFY_TOPIC
    NTFY_TOPIC = topic.strip()
    try:
        json.dump({"topic": NTFY_TOPIC}, open(NTFY_CONFIG_FILE, "w"))
    except Exception as e:
        print(f"[ntfy] Warning saving config: {e}")

def send_ntfy(title, message, tags=None, priority="urgent"):
    """
    Send real-time push notification via ntfy.sh.
    Uses JSON body to avoid HTTP header encoding issues with emojis/unicode.
    Priority 'urgent' breaks through Do-Not-Disturb on Android.
    """
    topic = load_ntfy_config()
    if not topic:
        print("[ntfy] No topic set. Configure via /api/ntfy-config or NTFY_TOPIC env var")
        return False
    try:
        import urllib.request

        # Use JSON body — avoids all HTTP header encoding issues with emojis
        payload = json.dumps({
            "topic":    topic,
            "title":    title,
            "message":  message,
            "priority": 5 if priority == "urgent" else 4,   # 5=urgent, 4=high
            "tags":     tags or ["rotating_light", "warning"],
            "actions": [{
                "action": "view",
                "label":  "Open Dashboard",
                "url":    "https://final-year-project-xi-one.vercel.app",
                "clear":  True
            }]
        }).encode("utf-8")

        req = urllib.request.Request(
            NTFY_SERVER,            # POST to https://ntfy.sh (not /topic)
            data    = payload,
            headers = {"Content-Type": "application/json"},
            method  = "POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            code = resp.getcode()
            print(f"[ntfy] Sent to '{topic}' — HTTP {code} ✓")
            return code == 200
    except Exception as e:
        print(f"[ntfy] Failed: {e}")
        return False

# ── Push ───────────────────────────────────────────────────────────────────────

_sub_lock = threading.Lock()


def load_subs():
    try:
        if os.path.exists(SUBS):
            return json.load(open(SUBS))
    except Exception:
        pass
    return []


def save_subs(subs):
    with _sub_lock:
        json.dump(subs, open(SUBS, "w"), indent=2)


def push_all(title, body, extra=None, **_):
    """
    Send Web Push to all subscribed devices.
    Works even when phone screen is OFF — exactly like SMS/WhatsApp.
    extra: dict with score, source, location, device, risk, url
    """
    if not VAPID_PRIV:
        print("[push] No VAPID key — set VAPID_PUBLIC_KEY + VAPID_PRIVATE_KEY env vars")
        return
    subs = load_subs()
    if not subs:
        print("[push] No subscribers")
        return
    try:
        from pywebpush import webpush, WebPushException
    except ImportError:
        print("[push] pywebpush not installed")
        return

    payload_dict = {
        "title":    title,
        "body":     body,
        "url":      "/pages/alerts.html",
        "tag":      "pft-threat",
        "risk":     "HIGH",
    }
    if extra:
        payload_dict.update(extra)

    payload = json.dumps(payload_dict)
    dead    = []
    sent    = 0

    for sub in subs:
        try:
            webpush(
                subscription_info=sub,
                data=payload,
                vapid_private_key=VAPID_PRIV,
                vapid_claims={"sub": VAPID_EMAIL},
                ttl=86400,           # Keep in push queue for 24h if phone offline
                timeout=10,
            )
            sent += 1
        except Exception as exc:
            print(f"[push] Failed for endpoint {str(sub.get('endpoint',''))[:40]}: {exc}")
            # Remove expired/invalid subscriptions
            dead.append(sub)

    if dead:
        save_subs([s for s in subs if s not in dead])

    print(f"[push] Sent to {sent}/{len(subs)} devices  ({len(dead)} expired removed)")


# ── Unified notification helper ──────────────────────────────────────────────

def _fire_ntfy_if_threat(payload, source, device_id, device_name, location, now):
    """Fire ntfy + web-push for any HIGH/MEDIUM/threat. Called for both cache-hit
    and fresh inference paths so notifications are NEVER silently skipped."""
    risk            = payload.get("risk", "SAFE")
    threat_detected = payload.get("threat_detected", False)
    threat_score    = float(payload.get("threat_score", 0))

    if not (threat_detected or risk in ("HIGH", "MEDIUM")):
        return

    multi = payload.get("multi_threat") or []
    top   = (multi[0]["label"] if multi else
             payload.get("top_threat_label") or
             (payload.get("all_sounds") or [{}])[0].get("label", "Unknown"))
    pct    = f"{threat_score*100:.1f}%"
    reason = payload.get("detection_reason", "")
    ts     = now.strftime("%Y-%m-%d %H:%M:%S")
    loc    = location or "Not available"
    did    = device_id[:16] if device_id and device_id != "unknown" else "Unknown"
    ntfy_pri = "urgent" if risk == "HIGH" else "high"

    ntfy_title = f"[{risk}] THREAT: {top.upper()}"
    ntfy_body  = (
        f"Score: {pct}  Risk: {risk}\n"
        f"Sound: {top}\n"
        f"Source: {source}  Device: {device_name} ({did})\n"
        f"Location: {loc}\n"
        f"Time: {ts}\n"
        f"Reason: {reason[:80] if reason else 'Threat class confirmed'}"
    )
    threading.Thread(
        target=send_ntfy,
        args=(ntfy_title, ntfy_body),
        kwargs={"tags": ["rotating_light","warning"], "priority": ntfy_pri},
        daemon=True,
    ).start()

    extra = {"score": pct, "source": source, "location": loc, "device": did,
             "risk": risk, "url": f"{FRONTEND_URL}/pages/alerts.html", "reason": reason}
    threading.Thread(
        target=push_all,
        args=(f"⚠ {risk}: {top.upper()}",
              f"Score {pct} · {source} · {reason[:40] if reason else 'Threat detected'}"),
        kwargs={"extra": extra},
        daemon=True,
    ).start()
    print(f"[notify] ntfy+push fired — risk={risk} score={pct} top={top}")


# ── Routes ─────────────────────────────────────────────────────────────────────

@app.route("/")
def health():
    """HuggingFace hits this to check if the container is healthy.
    Always returns 200 regardless of model state."""
    return jsonify({
        "status":      "ok",
        "app":         "PFT-AST",
        "version":     "4.2",
        "model_ready": MODEL_READY,
        "model_error": MODEL_ERROR,
    })


@app.route("/api/status")
def api_status():
    """Frontend polls this to know when the model is ready."""
    return jsonify({"ready": MODEL_READY, "error": MODEL_ERROR})


@app.route("/api/stats")
def api_stats():
    return jsonify(db_stats())


@app.route("/api/history")
def api_history():
    limit  = min(int(request.args.get("limit", 100)), 500)
    offset = int(request.args.get("offset", 0))
    return jsonify(db_query(
        "SELECT * FROM analyses ORDER BY id DESC LIMIT ? OFFSET ?",
        (limit, offset),
    ))


@app.route("/api/alerts")
def api_alerts():
    return jsonify(db_query(
        "SELECT * FROM analyses WHERE threat=1 ORDER BY id DESC LIMIT 50"
    ))


@app.route("/api/vapid-key")
def api_vapid_key():
    return jsonify({"key": VAPID_PUB or ""})


@app.route("/api/history/<int:row_id>")
def api_history_detail(row_id):
    """Return full analysis result for a single record (for history modal)."""
    rows = db_query("SELECT * FROM analyses WHERE id=?", (row_id,))
    if not rows:
        return jsonify({"error": "not found"}), 404
    row = rows[0]
    # Parse stored full_result JSON if available
    if row.get("full_result"):
        try:
            full = json.loads(row["full_result"])
            full["id"]        = row["id"]
            full["device_id"] = row.get("device_id", "unknown")
            full["location"]  = row.get("location", "")
            return jsonify(full)
        except Exception:
            pass
    # Fallback: return summary only
    return jsonify({
        "id":              row["id"],
        "threat_score":    row["score"],
        "risk":            row["risk"],
        "threat_detected": bool(row["threat"]),
        "top_class":       row.get("top_class",""),
        "source":          row.get("source","upload"),
        "duration":        row.get("duration"),
        "sample_rate":     row.get("sample_rate"),
        "date":            row.get("date",""),
        "time":            row.get("time",""),
        "device_id":       row.get("device_id","unknown"),
        "location":        row.get("location",""),
        "no_full_data":    True,
    })

@app.route("/api/subscribe", methods=["POST"])
def api_subscribe():
    sub = request.get_json()
    if not sub or "endpoint" not in sub:
        return jsonify({"error": "invalid"}), 400
    subs = load_subs()
    endpoints = [s["endpoint"] for s in subs]
    if sub["endpoint"] not in endpoints:
        subs.append(sub)
        save_subs(subs)
    return jsonify({"ok": True, "count": len(subs)})


@app.route("/api/unsubscribe", methods=["POST"])
def api_unsubscribe():
    ep = (request.get_json() or {}).get("endpoint", "")
    if ep:
        save_subs([s for s in load_subs() if s["endpoint"] != ep])
    return jsonify({"ok": True})


@app.route("/api/predict", methods=["POST"])
def api_predict():
    if not MODEL_READY:
        msg = MODEL_ERROR or "Model is still loading — please retry in 1-2 minutes"
        return jsonify({"error": msg, "ready": False}), 503

    if "audio" not in request.files:
        return jsonify({"error": "No audio file attached"}), 400

    f      = request.files["audio"]
    source = request.form.get("source", "upload")
    suffix = ".wav" if (f.filename or "").lower().endswith(".wav") else ".tmp"
    tmp    = tempfile.mktemp(suffix=suffix)

    try:
        f.save(tmp)

        # ── Extract form fields BEFORE cache check (fixes NameError) ─────────
        device_id   = request.form.get("device_id", "unknown")
        device_name = request.form.get("device_name", "Unknown Device")
        location    = request.form.get("location", "")

        # ── Cache check: same file = instant result ───────────────────────────
        audio_hash = _file_hash(tmp)
        cached_payload = _cache_get(audio_hash)
        if cached_payload:
            print(f"[cache] HIT {audio_hash[:12]}... returning instantly")
            now    = datetime.now()
            row_id = db_insert({
                "score":       cached_payload["threat_score"],
                "risk":        cached_payload["risk"],
                "threat":      int(cached_payload["threat_detected"]),
                "top_class":   (cached_payload.get("all_sounds") or [{}])[0].get("label","unknown"),
                "source":      source,
                "duration":    cached_payload.get("duration", 0),
                "sample_rate": cached_payload.get("sample_rate", 16000),
                "date":        now.strftime("%Y-%m-%d"),
                "time":        now.strftime("%H:%M:%S"),
                "device_id":   device_id,
                "location":    location,
                "full_result": json.dumps(cached_payload),
            })
            hit_payload = {**cached_payload, "id": row_id, "source": source,
                           "date": now.strftime("%Y-%m-%d"),
                           "time": now.strftime("%H:%M:%S"),
                           "stats": db_stats(), "cache_hit": True}
            socketio.emit("analysis_result", hit_payload, namespace="/")
            # ── Fire ntfy for cache hits too (same audio = same threat) ──────
            _fire_ntfy_if_threat(cached_payload, source, device_id, device_name, location, now)
            return jsonify(hit_payload)

        from audio_processor import load_audio, generate_spectrogram_base64, generate_waveform_base64
        from predict import run_prediction
        from concurrent.futures import ThreadPoolExecutor

        waveform, sr = load_audio(tmp)
        # Run inference + both images in parallel for faster response
        with ThreadPoolExecutor(max_workers=3) as pool:
            fut_r = pool.submit(run_prediction, waveform, sr)
            fut_s = pool.submit(generate_spectrogram_base64, waveform, sr)
            fut_w = pool.submit(generate_waveform_base64, waveform, sr)
            result   = fut_r.result()
            spec     = fut_s.result()
            wave_img = fut_w.result()
        now = datetime.now()

        # Store full result as JSON (for history detail view)
        full_json = json.dumps({
            **result,
            "spectrogram":  spec,
            "waveform_img": wave_img,
            "source":       source,
            "date":         now.strftime("%Y-%m-%d"),
            "time":         now.strftime("%H:%M:%S"),
            "device_id":    device_id,
            "location":     location,
        })

        row_id = db_insert({
            "score":       round(result["threat_score"], 4),
            "risk":        result["risk"],
            "threat":      int(result["threat_detected"]),
            "top_class":   result["all_sounds"][0]["label"] if result["all_sounds"] else "unknown",
            "source":      source,
            "duration":    result["duration"],
            "sample_rate": sr,
            "date":        now.strftime("%Y-%m-%d"),
            "time":        now.strftime("%H:%M:%S"),
            "device_id":   device_id,
            "location":    location,
            "full_result": full_json,
        })

        payload = {
            **result,
            "id":           row_id,
            "spectrogram":  spec,
            "waveform_img": wave_img,
            "source":       source,
            "date":         now.strftime("%Y-%m-%d"),
            "time":         now.strftime("%H:%M:%S"),
            "stats":        db_stats(),
            "cache_hit":    False,
        }
        # Store in cache for instant replay
        _cache_set(audio_hash, {**result, "spectrogram": spec, "waveform_img": wave_img,
                                 "duration": result.get("duration"), "sample_rate": sr})

        socketio.emit("analysis_result", payload, namespace="/")

        # ── Fire ntfy + web-push for HIGH/MEDIUM/threat (unified) ──────────────
        _fire_ntfy_if_threat(result, source, device_id, device_name, location, now)

        return jsonify(payload)

    except Exception as exc:
        print(traceback.format_exc())
        return jsonify({"error": str(exc)}), 500
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


@app.route("/api/explain", methods=["POST"])
def api_explain():
    """Generate a plain-English AI explanation of a prediction result using Claude."""
    data = request.get_json() or {}
    threat_detected = data.get("threat_detected", False)
    risk            = data.get("risk", "SAFE")
    threat_score    = float(data.get("threat_score", 0))
    top_class       = data.get("top_threat_class") or data.get("top_class", "unknown")
    det_reason      = data.get("detection_reason", "")
    all_sounds      = data.get("all_sounds", [])
    duration        = float(data.get("duration", 0))
    source          = data.get("source", "upload")

    top5 = ", ".join(s["label"] for s in all_sounds[:5]) if all_sounds else "unknown"

    prompt = (
        "You are an acoustic threat analysis AI assistant helping a security operator understand an audio analysis result.\n\n"
        f"Analysis Result:\n"
        f"- Threat Detected: {threat_detected}\n"
        f"- Risk Level: {risk}\n"
        f"- Threat Score: {threat_score:.1%}\n"
        f"- Primary Sound Class: {top_class}\n"
        f"- Top 5 Audio Classes: {top5}\n"
        f"- Detection Reason: {det_reason}\n"
        f"- Audio Duration: {duration:.1f}s  Source: {source}\n\n"
        "Respond ONLY with this JSON (no markdown, no preamble):\n"
        '{"summary":"One sentence verdict.","what_was_heard":"2-3 sentences on what was detected.",'
        '"threat_assessment":"2-3 sentences on danger level.","recommended_action":"One clear action.",'
        '"confidence_note":"One sentence on confidence/caveats."}'
    )

    ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
    fallback = {
        "ok": False,
        "summary": ("THREAT DETECTED" if threat_detected else "No acoustic threat detected") + f" — Score: {threat_score:.1%}",
        "what_was_heard": f"Top sounds detected: {top5}.",
        "threat_assessment": f"Risk: {risk}. Score_t = {threat_score:.3f}. {'Matches threat class pattern.' if threat_detected else 'Below detection threshold.'}",
        "recommended_action": "Investigate and verify threat immediately." if threat_detected else "Continue monitoring normally.",
        "confidence_note": f"Detection reason: {det_reason or 'score threshold'}.",
    }

    if not ANTHROPIC_API_KEY:
        return jsonify(fallback)

    try:
        import urllib.request as _ureq
        body = json.dumps({
            "model": "claude-haiku-4-5-20251001",
            "max_tokens": 600,
            "system": "You are a precise acoustic threat analysis assistant. Always respond with valid JSON only.",
            "messages": [{"role": "user", "content": prompt}]
        }).encode()
        req = _ureq.Request(
            "https://api.anthropic.com/v1/messages",
            data=body,
            headers={"Content-Type": "application/json",
                     "x-api-key": ANTHROPIC_API_KEY,
                     "anthropic-version": "2023-06-01"},
            method="POST",
        )
        with _ureq.urlopen(req, timeout=15) as resp:
            raw = json.loads(resp.read())["content"][0]["text"].strip()
            if raw.startswith("```"):
                raw = raw.split("```")[1]
                if raw.startswith("json"):
                    raw = raw[4:]
            return jsonify({"ok": True, **json.loads(raw)})
    except Exception as e:
        print(f"[explain] Error: {e}")
        fallback["error"] = str(e)[:80]
        return jsonify(fallback)


@app.route("/api/ntfy-config", methods=["GET"])
def api_ntfy_get():
    """Get current ntfy topic."""
    topic = load_ntfy_config()
    return jsonify({
        "topic":      topic,
        "configured": bool(topic),
        "server":     NTFY_SERVER,
        "app_url":    "https://ntfy.sh",
    })

@app.route("/api/ntfy-config", methods=["POST"])
def api_ntfy_set():
    """Save ntfy topic from frontend settings page."""
    data  = request.get_json() or {}
    topic = data.get("topic", "").strip()
    if not topic:
        return jsonify({"ok": False, "error": "Topic cannot be empty"}), 400
    if len(topic) < 3:
        return jsonify({"ok": False, "error": "Topic too short — use at least 3 characters"}), 400
    save_ntfy_config(topic)
    print(f"[ntfy] Topic saved: {topic}")
    return jsonify({"ok": True, "topic": topic, "subscribe_url": f"{NTFY_SERVER}/{topic}"})

@app.route("/api/ntfy-test", methods=["POST"])
def api_ntfy_test():
    """Send a test ntfy notification to verify setup."""
    topic = load_ntfy_config()
    if not topic:
        return jsonify({"ok": False, "error": "No ntfy topic configured. Set it in Alerts page first."})

    ok = send_ntfy(
        title   = "PFT-AST Test Alert",
        message = (
            "ntfy is working correctly!\n\n"
            "When a threat is detected you will receive:\n"
            "- Threat class and score\n"
            "- Location and device ID\n"
            "- Timestamp\n\n"
            "This notification works even when screen is OFF."
        ),
        tags     = ["white_check_mark", "bell"],
        priority = "high",
    )
    if ok:
        return jsonify({"ok": True,  "topic": topic, "message": f"Test sent to '{topic}' — check your ntfy app!"})
    else:
        return jsonify({"ok": False, "error": "Failed to send — check your topic name and internet connection"})

@app.route("/api/ntfy-debug", methods=["GET"])
def api_ntfy_debug():
    """Diagnostic endpoint — shows ntfy config status and sends a live test."""
    topic = load_ntfy_config()
    result = {
        "topic_configured": bool(topic),
        "topic": topic or "(not set)",
        "server": NTFY_SERVER,
        "frontend_url": FRONTEND_URL,
        "ntfy_env_var": bool(os.environ.get("NTFY_TOPIC")),
        "config_file_exists": os.path.exists(NTFY_CONFIG_FILE),
    }
    if topic:
        ok = send_ntfy(
            title="PFT-AST Debug Check",
            message=f"Debug ping from server. Topic: {topic}. If you see this, ntfy is working!",
            tags=["magnifying_glass"],
            priority="default",
        )
        result["test_sent"] = ok
        result["message"] = "Debug notification sent — check your ntfy app" if ok else "Send failed — check server logs"
    else:
        result["message"] = "No topic configured. Go to Alerts page and set your ntfy topic."
    return jsonify(result)


@app.route("/api/test-push", methods=["POST"])
def api_test_push():
    """
    Send a test push notification to all subscribed devices.
    Use this to verify notifications work on your phone.
    """
    subs = load_subs()
    if not subs:
        return jsonify({"ok": False, "error": "No subscribers — enable push notifications first", "count": 0})
    if not VAPID_PRIV:
        return jsonify({"ok": False, "error": "VAPID keys not configured on server", "count": 0})

    extra = {
        "score":    "TEST",
        "source":   "test",
        "location": "Test notification",
        "device":   "Server",
        "risk":     "HIGH",
        "url":      "/pages/alerts.html",
    }
    threading.Thread(
        target=push_all,
        args=("🔔 PFT-AST Test Alert", "Push notifications are working! You will receive real threat alerts like this.", extra),
        daemon=True,
    ).start()
    return jsonify({"ok": True, "count": len(subs), "message": f"Test sent to {len(subs)} device(s)"})

# ── Socket.IO events ──────────────────────────────────────────────────────────

@socketio.on("connect")
def on_connect():
    emit("stats_update",  db_stats())
    emit("model_status",  {"ready": MODEL_READY, "error": MODEL_ERROR})


@socketio.on("disconnect")
def on_disconnect():
    pass


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 7860))

    print("=" * 55)
    print(f"  PFT-AST v4.2  →  http://0.0.0.0:{port}")
    print("  Server starts FIRST — model loads in background")
    print("=" * 55)

    # Step 1: initialise DB and VAPID (fast, no download)
    init_db()
    init_vapid()

    # Step 2: kick off model download in background thread
    # The server will be healthy on port 7860 BEFORE this finishes
    threading.Thread(target=load_model_in_background, daemon=True).start()

    # Step 3: start the server immediately
    # async_mode=threading — no eventlet, no monkey-patching
    socketio.run(
        app,
        host="0.0.0.0",
        port=port,
        debug=False,
        use_reloader=False,
        allow_unsafe_werkzeug=True,
    )
