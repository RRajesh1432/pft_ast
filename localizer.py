"""
localizer.py  — Multi-Device Acoustic Source Localisation  (Idea 3)
=====================================================================
Uses Time Difference of Arrival (TDOA) from multiple devices to
estimate the 2D position of a threat sound source on a floor plan.

How TDOA works
--------------
If Device A detects a sound at time T_A and Device B detects the
same sound at time T_B, the difference Δt = T_A - T_B tells us:

    dist(source→A) - dist(source→B) = Δt × speed_of_sound

This defines a hyperbola in 2D space. With 3+ devices we get 3+
hyperbolas whose intersection is the source position. We solve this
as a least-squares optimisation problem.

Coordinate system
-----------------
The floor plan is a normalised 0–100 grid (percentage of room width/height).
Device positions are stored as (x, y) in this grid.
The estimated source position is returned in the same grid.

Minimum requirements
--------------------
- At least 2 devices to get any estimate (but accuracy is low)
- At least 3 devices for reliable triangulation
- All detections must be within CLUSTER_WINDOW_MS of each other

Accuracy notes
--------------
On a real deployment, clock synchronisation between phones matters.
NTP sync (±50ms) is sufficient for room-scale (10m) localisation.
Web browsers use performance.now() — we compensate with server receive
timestamps and network latency estimation.
"""

import math, time, threading
from collections import defaultdict

SPEED_OF_SOUND  = 343.0        # m/s
CLUSTER_WINDOW  = 3.0          # seconds — events within this window are grouped
MIN_DEVICES     = 2            # minimum devices needed to attempt localisation
ROOM_SCALE      = 20.0         # assume floor plan = 20m × 20m (adjustable)
MAX_EVENTS_KEPT = 200          # rolling buffer size

# In-memory event buffer: list of dicts
# { device_id, device_name, x, y, timestamp_ms, score, top_class, analysis_id }
_events      = []
_events_lock = threading.Lock()

# Latest localisation result
_last_result      = None
_last_result_lock = threading.Lock()


# ── Event ingestion ────────────────────────────────────────────────────────────

def record_event(device_id: str, device_name: str,
                 x: float, y: float,
                 timestamp_ms: float,
                 score: float, top_class: str,
                 analysis_id: int):
    """Called by app.py whenever a threat is detected."""
    event = {
        "device_id":   device_id,
        "device_name": device_name,
        "x": x, "y": y,
        "timestamp_ms": timestamp_ms,
        "score":        score,
        "top_class":    top_class,
        "analysis_id":  analysis_id,
        "received_at":  time.time(),
    }
    with _events_lock:
        _events.append(event)
        # Keep buffer bounded
        if len(_events) > MAX_EVENTS_KEPT:
            _events.pop(0)


# ── Clustering ────────────────────────────────────────────────────────────────

def _cluster_recent_events():
    """
    Group events into temporal clusters (events within CLUSTER_WINDOW seconds).
    Returns the most recent cluster that has >= MIN_DEVICES distinct devices.
    """
    now = time.time()
    with _events_lock:
        recent = [e for e in _events
                  if (now - e["received_at"]) < CLUSTER_WINDOW * 3]

    if len(recent) < MIN_DEVICES:
        return []

    # Sort by received time, cluster greedily
    recent.sort(key=lambda e: e["received_at"])
    clusters = []
    current  = [recent[0]]

    for ev in recent[1:]:
        if ev["received_at"] - current[0]["received_at"] <= CLUSTER_WINDOW:
            current.append(ev)
        else:
            if len({e["device_id"] for e in current}) >= MIN_DEVICES:
                clusters.append(current)
            current = [ev]

    if len({e["device_id"] for e in current}) >= MIN_DEVICES:
        clusters.append(current)

    return clusters[-1] if clusters else []


# ── TDOA solver ───────────────────────────────────────────────────────────────

def _tdoa_residuals(source_xy, devices):
    """
    Compute residuals for the TDOA system.
    source_xy: (sx, sy) in metres
    devices: list of (x_m, y_m, t_sec) — position in metres, detection time in seconds
    """
    sx, sy = source_xy
    # Use first device as reference
    ref_x, ref_y, ref_t = devices[0]
    ref_dist = math.sqrt((sx - ref_x)**2 + (sy - ref_y)**2)

    residuals = []
    for (dx, dy, dt) in devices[1:]:
        d_dist     = math.sqrt((sx - dx)**2 + (sy - dy)**2)
        measured   = (dt - ref_t) * SPEED_OF_SOUND   # metres
        predicted  = d_dist - ref_dist
        residuals.append((predicted - measured) ** 2)

    return sum(residuals)


def _grid_search(devices, grid_size=100):
    """
    Coarse grid search to find a good starting point for optimisation.
    Searches a ROOM_SCALE × ROOM_SCALE grid.
    """
    best_err  = float("inf")
    best_pos  = (ROOM_SCALE / 2, ROOM_SCALE / 2)
    step      = ROOM_SCALE / grid_size

    for ix in range(grid_size):
        for iy in range(grid_size):
            sx  = ix * step
            sy  = iy * step
            err = _tdoa_residuals((sx, sy), devices)
            if err < best_err:
                best_err  = err
                best_pos  = (sx, sy)

    return best_pos


def _nelder_mead(f, x0, tol=1e-4, max_iter=500):
    """
    Minimal Nelder-Mead simplex optimiser (no scipy dependency).
    Minimises f(x) where x is a 2D point.
    """
    alpha, gamma, rho, sigma = 1.0, 2.0, 0.5, 0.5
    d = len(x0)
    simplex = [list(x0)]
    for i in range(d):
        pt = list(x0)
        pt[i] += 0.5
        simplex.append(pt)

    for _ in range(max_iter):
        simplex.sort(key=lambda v: f(v))
        if f(simplex[-1]) - f(simplex[0]) < tol:
            break

        centroid = [sum(simplex[i][j] for i in range(d)) / d for j in range(d)]

        # Reflect
        refl = [centroid[j] + alpha * (centroid[j] - simplex[-1][j]) for j in range(d)]
        if f(simplex[0]) <= f(refl) < f(simplex[-2]):
            simplex[-1] = refl
            continue

        # Expand
        if f(refl) < f(simplex[0]):
            exp = [centroid[j] + gamma * (refl[j] - centroid[j]) for j in range(d)]
            simplex[-1] = exp if f(exp) < f(refl) else refl
            continue

        # Contract
        cont = [centroid[j] + rho * (simplex[-1][j] - centroid[j]) for j in range(d)]
        if f(cont) < f(simplex[-1]):
            simplex[-1] = cont
            continue

        # Shrink
        best = simplex[0]
        simplex = [best] + [
            [best[j] + sigma * (simplex[i][j] - best[j]) for j in range(d)]
            for i in range(1, d + 1)
        ]

    return simplex[0]


def _estimate_source(cluster):
    """
    Given a cluster of events, estimate the 2D source position.
    Returns dict with x, y (0-100 grid), confidence, device_count, error_m.
    """
    # De-duplicate per device (keep earliest detection)
    by_device = {}
    for ev in cluster:
        did = ev["device_id"]
        if did not in by_device or ev["timestamp_ms"] < by_device[did]["timestamp_ms"]:
            by_device[did] = ev

    devs = list(by_device.values())
    n    = len(devs)

    if n < MIN_DEVICES:
        return None

    # Convert grid coords (0-100) to metres
    devices_m = [
        (d["x"] / 100 * ROOM_SCALE,
         d["y"] / 100 * ROOM_SCALE,
         d["timestamp_ms"] / 1000.0)
        for d in devs
    ]

    # Normalise timestamps to smallest
    t0        = min(d[2] for d in devices_m)
    devices_m = [(d[0], d[1], d[2] - t0) for d in devices_m]

    # Coarse grid search → Nelder-Mead refinement
    x0      = _grid_search(devices_m, grid_size=50)
    refined = _nelder_mead(lambda p: _tdoa_residuals(p, devices_m), x0)

    sx_m, sy_m = refined
    error_m    = math.sqrt(_tdoa_residuals(refined, devices_m))

    # Clip to room bounds
    sx_m = max(0.0, min(ROOM_SCALE, sx_m))
    sy_m = max(0.0, min(ROOM_SCALE, sy_m))

    # Convert back to 0-100 grid
    sx_grid = round(sx_m / ROOM_SCALE * 100, 1)
    sy_grid = round(sy_m / ROOM_SCALE * 100, 1)

    # Confidence: higher with more devices, lower with higher residual error
    raw_conf  = max(0.0, 1.0 - error_m / (ROOM_SCALE * 0.5))
    device_bonus = min(1.0, (n - 1) / 3)
    confidence   = round(min(1.0, raw_conf * (0.5 + 0.5 * device_bonus)), 2)

    top_class  = devs[0].get("top_class", "unknown")
    avg_score  = sum(d.get("score", 0) for d in devs) / n

    return {
        "source_x":     sx_grid,
        "source_y":     sy_grid,
        "confidence":   confidence,
        "error_m":      round(error_m, 2),
        "device_count": n,
        "devices":      [
            {"id": d["device_id"], "name": d["device_name"],
             "x": d["x"], "y": d["y"], "score": round(d["score"], 3)}
            for d in devs
        ],
        "top_class":    top_class,
        "avg_score":    round(avg_score, 3),
        "timestamp":    max(d["timestamp_ms"] for d in devs),
    }


# ── Public API ────────────────────────────────────────────────────────────────

def try_localise():
    """
    Attempt to localise from the current event buffer.
    Returns a localisation result dict, or None if not enough data.
    Caches the result for broadcast.
    """
    cluster = _cluster_recent_events()
    if not cluster:
        return None

    result = _estimate_source(cluster)
    if result:
        with _last_result_lock:
            global _last_result
            _last_result = result
    return result


def get_last_result():
    with _last_result_lock:
        return _last_result


def get_recent_events(limit=50):
    with _events_lock:
        return list(reversed(_events[-limit:]))
