"""Network connectivity monitoring + deployment pause/resume orchestration.

The link is watched through ONE mockable seam — `ConnectivityProbe` — whose default
implementation is deterministic and entirely offline (jitter is a pure function of the
current minute, exactly like the simulation in `app.routes.deployments`). No socket is
ever opened. `set_probe()` swaps in a fake for tests or a real probe later.

State is SHARED with the deploy loop, not duplicated:
    connectivity_checks  {online, latency_ms, bandwidth_kbps, degraded, source, timestamp}
        source="simulated" rows are the authoritative link state (flipped by
        POST /api/connectivity/simulate); source="probe" rows are observations.
    deployments          the pause fields (`sync_state`, `paused_at`, `auto_paused`,
                         `paused_from_status`) that /pause and /resume already write.

`app.routes.deployments` keeps owning the HTTP surface; this module is the importable
logic behind it.
"""

from __future__ import annotations

import hashlib
import random

from app import core, db
from app.models.deployment import SYNC_PAUSED, SYNC_SYNCED

CONNECTIVITY_CHECKS = "connectivity_checks"
DEPLOYMENTS = "deployments"
BIG_LIMIT = 100_000

DEFAULT_LATENCY_MS = 46
DEFAULT_BANDWIDTH_KBPS = 8400
PROBE_INTERVAL_SECONDS = 15

# Anything worse than this on a live link counts as degraded (pause-worthy).
DEGRADED_LATENCY_MS = 300
DEGRADED_BANDWIDTH_KBPS = 512

# Deployment statuses that can be interrupted mid-flight.
IN_FLIGHT = ("queued", "building", "deploying")
RESUMABLE_STATUSES = ("queued", "building", "deploying", "success", "failed",
                      "rolled_back", "cancelled", "paused")


# ================================================================ mockable probe

class ConnectivityProbe:
    """Deterministic offline link probe. Subclass + `set_probe()` to replace."""

    name = "synthetic-probe"

    @staticmethod
    def _rng(*parts) -> random.Random:
        digest = hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()
        return random.Random(int(digest[:16], 16))

    def baseline(self) -> dict:
        """The authoritative link state — the latest simulated flip, or "online"."""
        rows = db.find(CONNECTIVITY_CHECKS, {"source": "simulated"}, limit=BIG_LIMIT)
        if not rows:
            return {"online": True, "latency_ms": DEFAULT_LATENCY_MS,
                    "bandwidth_kbps": DEFAULT_BANDWIDTH_KBPS, "timestamp": 0}
        # Two flips inside the same second must not tie: `checked_at` is an ISO timestamp
        # with microseconds (written by this module and by app.routes.deployments), and it
        # sorts lexicographically, so it breaks the tie deterministically.
        row = max(rows, key=lambda r: (int(r.get("timestamp") or 0),
                                       str(r.get("checked_at") or "")))
        return {
            "online": bool(row.get("online", True)),
            "latency_ms": int(row.get("latency_ms") or DEFAULT_LATENCY_MS),
            "bandwidth_kbps": int(row.get("bandwidth_kbps") or DEFAULT_BANDWIDTH_KBPS),
            "timestamp": int(row.get("timestamp") or 0),
        }

    def measure(self) -> dict:
        """One observation: latency/bandwidth jitter keyed to the current minute."""
        state = self.baseline()
        jitter = self._rng("probe", core.now() // 60)
        if state["online"]:
            latency = max(8, state["latency_ms"] + jitter.randint(-9, 14))
            bandwidth = max(64, state["bandwidth_kbps"] + jitter.randint(-420, 420))
        else:
            latency, bandwidth = 0, 0
        return {
            "online": state["online"],
            "latency_ms": latency,
            "bandwidth_kbps": bandwidth,
            "degraded": bool(state["online"] and (latency > DEGRADED_LATENCY_MS
                                                  or bandwidth < DEGRADED_BANDWIDTH_KBPS)),
            "source": "probe",
            "checked_at": core.iso(),
            "timestamp": core.now(),
        }

    def describe(self) -> dict:
        return {"probe": self.name, "live": False,
                "interval_seconds": PROBE_INTERVAL_SECONDS}


_probe: ConnectivityProbe = ConnectivityProbe()


def get_probe() -> ConnectivityProbe:
    return _probe


def set_probe(probe: ConnectivityProbe) -> ConnectivityProbe:
    global _probe
    _probe = probe
    return _probe


def reset_probe() -> ConnectivityProbe:
    return set_probe(ConnectivityProbe())


# ================================================================ state

def _all(collection: str, flt: dict | None = None) -> list[dict]:
    return db.find(collection, flt, limit=BIG_LIMIT)


def paused_deployment_ids() -> list[str]:
    return [d["id"] for d in _all(DEPLOYMENTS, {"sync_state": SYNC_PAUSED})]


def probe_state(*, record: bool = False) -> dict:
    """Current link health. `record=True` appends a throttled `connectivity_checks` row."""
    sample = get_probe().measure()
    sample["paused_deployments"] = paused_deployment_ids()
    if record:
        rows = db.find(CONNECTIVITY_CHECKS, {"source": "probe"},
                       sort=("timestamp", -1), limit=1)
        last = int(rows[0].get("timestamp") or 0) if rows else 0
        if core.now() - last >= PROBE_INTERVAL_SECONDS:
            db.insert(CONNECTIVITY_CHECKS, {**sample, "source": "probe"})
    return sample


def set_link_state(*, online: bool, latency_ms: int | None = None,
                   bandwidth_kbps: int | None = None,
                   paused_deployments: list[str] | None = None) -> dict:
    """Flip the authoritative link state (what POST /api/connectivity/simulate stores)."""
    latency = int(latency_ms if latency_ms is not None
                  else (DEFAULT_LATENCY_MS if online else 0))
    bandwidth = int(bandwidth_kbps if bandwidth_kbps is not None
                    else (DEFAULT_BANDWIDTH_KBPS if online else 0))
    return db.insert(CONNECTIVITY_CHECKS, {
        "online": bool(online),
        "latency_ms": latency,
        "bandwidth_kbps": bandwidth,
        "degraded": bool(online and (latency > DEGRADED_LATENCY_MS
                                     or bandwidth < DEGRADED_BANDWIDTH_KBPS)),
        "checked_at": core.iso(),
        "timestamp": core.now(),
        "source": "simulated",
        "paused_deployments": paused_deployments or [],
    })


def should_pause(state: dict | None = None, *, pause_on_degraded: bool = False) -> bool:
    """True when in-flight work must stop: the link is down (or degraded, if asked)."""
    state = state if state is not None else probe_state()
    if not state.get("online", True):
        return True
    return bool(pause_on_degraded and state.get("degraded"))


def should_resume(state: dict | None = None) -> bool:
    """True when auto-paused work can safely continue."""
    state = state if state is not None else probe_state()
    return bool(state.get("online", True)) and not state.get("degraded")


def auto_pause_enabled(user_id: str) -> bool:
    row = db.find_one("user_settings", {"user_id": user_id}) or {}
    return bool(row.get("auto_pause_on_connectivity_loss", True))


# ================================================================ orchestration

def _log(deployment_id: str, message: str, level: str = "info") -> None:
    prior = len(_all("deployment_logs", {"deployment_id": deployment_id}))
    db.insert("deployment_logs", {
        "deployment_id": deployment_id,
        "timestamp": core.now(),
        "level": level,
        "message": message,
        "phase": "sync",
        "line_no": prior + 1,
    })


def _snapshot(dep: dict, message: str) -> None:
    db.insert("deployment_status", {
        "deployment_id": dep.get("id", ""),
        "project_id": dep.get("project_id", ""),
        "status": dep.get("status", ""),
        "phase": dep.get("phase", ""),
        "progress_percent": dep.get("progress_percent", 0),
        "sync_state": dep.get("sync_state", SYNC_SYNCED),
        "message": message,
        "timestamp": core.now(),
    })


def is_paused(deployment: dict) -> bool:
    return deployment.get("sync_state") == SYNC_PAUSED


def pause_deployment(deployment: dict, *, reason: str, user: dict | None = None,
                     automatic: bool = False) -> dict:
    """Pause one deployment. Idempotent: an already-paused deploy is returned unchanged."""
    if is_paused(deployment):
        return deployment
    changes = {
        "sync_state": SYNC_PAUSED,
        "paused_from_status": deployment.get("status", ""),
        "paused_at": core.now(),
        "pause_reason": "connectivity_lost" if automatic else "manual",
        "auto_paused": bool(automatic),
        "updated_at": core.now(),
    }
    if deployment.get("status") in IN_FLIGHT:
        changes["status"] = SYNC_PAUSED  # "paused" is both a status and a sync state
    db.update(DEPLOYMENTS, {"id": deployment["id"]}, changes)
    updated = db.find_one(DEPLOYMENTS, {"id": deployment["id"]}) or {**deployment, **changes}

    message = f"Sync paused — {reason}"
    _log(deployment["id"], message, level="warn")
    _snapshot(updated, message)
    core.log_event(deployment["id"], "deployment.paused",
                   project_id=updated.get("project_id", ""),
                   user_id=(user or {}).get("id", ""), details=reason,
                   status=updated.get("status", ""))
    core.audit("deployment.paused", user=user, resource_type="deployment",
               resource_id=deployment["id"], project_id=updated.get("project_id", ""),
               changes={"reason": reason, "automatic": bool(automatic)},
               category="deployment")
    _notify(updated, user, severity="warning", title="paused",
            message="Connection lost — the deploy was paused and will resume "
                    "automatically." if automatic else message)
    return updated


def resume_deployment(deployment: dict, *, reason: str, user: dict | None = None,
                      automatic: bool = False) -> dict:
    """Resume a paused deployment, restoring the status it held when it was paused."""
    if not is_paused(deployment):
        return deployment
    restored = deployment.get("paused_from_status") or deployment.get("status", "")
    changes = {
        "sync_state": SYNC_SYNCED,
        "paused_from_status": "",
        "pause_reason": "",
        "auto_paused": False,
        "resumed_at": core.now(),
        "updated_at": core.now(),
    }
    if deployment.get("status") == SYNC_PAUSED:
        changes["status"] = restored if restored in RESUMABLE_STATUSES else "building"
    db.update(DEPLOYMENTS, {"id": deployment["id"]}, changes)
    updated = db.find_one(DEPLOYMENTS, {"id": deployment["id"]}) or {**deployment, **changes}

    message = f"Sync resumed — {reason}"
    _log(deployment["id"], message, level="success")
    _snapshot(updated, message)
    core.log_event(deployment["id"], "deployment.resumed",
                   project_id=updated.get("project_id", ""),
                   user_id=(user or {}).get("id", ""), details=reason,
                   status=updated.get("status", ""))
    core.audit("deployment.resumed", user=user, resource_type="deployment",
               resource_id=deployment["id"], project_id=updated.get("project_id", ""),
               changes={"reason": reason, "automatic": bool(automatic)},
               category="deployment")
    _notify(updated, user, severity="success", title="resumed",
            message="Back online — the paused deploy resumed where it left off."
                    if automatic else message)
    return updated


def _notify(deployment: dict, user: dict | None, *, severity: str, title: str,
            message: str) -> None:
    project = db.find_one("projects", {"id": deployment.get("project_id", "")}) or {}
    for target in {project.get("owner_id", ""), (user or {}).get("id", "")}:
        if target:
            core.notify(target, type="deployment", severity=severity,
                        title=f"{project.get('name', 'Project')} · {title}",
                        message=message,
                        meta={"deployment_id": deployment.get("id", ""),
                              "project_id": deployment.get("project_id", "")})


def reconcile(*, user: dict | None = None, project_ids: set[str] | None = None,
              state: dict | None = None) -> dict:
    """Bring every deployment in line with the current link state.

    Offline -> pause everything in flight (flagged `auto_paused`).
    Online  -> resume exactly what connectivity paused; manual pauses are left alone.
    """
    state = state if state is not None else probe_state()
    affected: list[dict] = []

    def in_scope(dep: dict) -> bool:
        return project_ids is None or dep.get("project_id") in project_ids

    if should_pause(state):
        for dep in _all(DEPLOYMENTS):
            if not in_scope(dep) or is_paused(dep) or dep.get("status") not in IN_FLIGHT:
                continue
            affected.append(pause_deployment(
                dep, reason="connectivity lost — upload and sync paused",
                user=user, automatic=True))
        action = "paused"
    else:
        for dep in _all(DEPLOYMENTS, {"auto_paused": True}):
            if not in_scope(dep) or not is_paused(dep):
                continue
            affected.append(resume_deployment(
                dep, reason="connectivity restored — resuming from the last acknowledged "
                            "chunk", user=user, automatic=True))
        action = "resumed"

    if affected:
        db.insert(CONNECTIVITY_CHECKS, {
            **{k: v for k, v in state.items() if k != "paused_deployments"},
            "source": "reconcile",
            "paused_deployments": [d["id"] for d in affected],
            "timestamp": core.now(),
            "checked_at": core.iso(),
        })
    return {
        "action": action if affected else "none",
        "online": bool(state.get("online", True)),
        "degraded": bool(state.get("degraded")),
        "reason": "link is offline" if not state.get("online", True) else "link is healthy",
        "affected": affected,
        "count": len(affected),
    }


def history(limit: int = 50, source: str = "") -> list[dict]:
    """Recent connectivity observations, newest first."""
    rows = _all(CONNECTIVITY_CHECKS, {"source": source} if source else None)
    rows.sort(key=lambda r: int(r.get("timestamp") or 0), reverse=True)
    return rows[:max(1, limit)]
