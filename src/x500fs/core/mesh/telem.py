"""Build a compact :class:`Telem` from the observation store (vehicle-filtered MAVLink).

Shared by the Pi service (live MAVLink via mavlink-router) and the simulator,
so the simulated LoRa link carries exactly what the real one would.
"""

from __future__ import annotations

from ..mav import parse as P
from ..observations import Snapshot
from .proto import Telem

HB_FRESH_S = 3.0
MSG_FRESH_S = 10.0       # older vehicle values are sent as "unknown", never as current


def _fresh(snap: Snapshot, name: str, max_age: float = MSG_FRESH_S) -> dict | None:
    o = snap.get(f"mav.msg.{name}")
    if o is None or not isinstance(o.value, dict) or o.age(snap.now_mono) > max_age:
        return None
    return o.value


def gcs_age_s(snap: Snapshot) -> int | None:
    """Seconds since any GCS HEARTBEAT (e.g. Mission Planner over cellular) was seen."""
    best = None
    for o in snap.with_prefix("mav.peer."):
        if isinstance(o.value, dict) and P.is_gcs_heartbeat(o.value):
            age = o.age(snap.now_mono)
            best = age if best is None else min(best, age)
    return None if best is None else int(best)


def build(snap: Snapshot, *, lte: int = 0, tailscale_up: bool = False, pi_temp_c: float | None = None,
          commands_enabled: bool = False, reply_to: int = 0) -> Telem:
    t = Telem(lte=lte, tailscale_up=tailscale_up, pi_temp_c=pi_temp_c, commands_enabled=commands_enabled,
              reply_to=reply_to, gcs_age_s=gcs_age_s(snap))
    hb_obs = snap.get("mav.msg.HEARTBEAT")
    if hb_obs is not None and isinstance(hb_obs.value, dict):
        age = hb_obs.age(snap.now_mono)
        t.hb_age_s = age
        if age <= HB_FRESH_S:
            hb = hb_obs.value
            t.vehicle_link = True
            t.armed = P.is_armed(hb)
            cm = hb.get("custom_mode")
            t.custom_mode = cm if isinstance(cm, int) and not isinstance(cm, bool) else None
            ss = hb.get("system_status")
            t.system_status = ss if isinstance(ss, int) and not isinstance(ss, bool) else None
    gp = _fresh(snap, "GLOBAL_POSITION_INT")
    if gp:
        lat, lon = gp.get("lat"), gp.get("lon")
        if isinstance(lat, int) and isinstance(lon, int) and (lat, lon) != (0, 0):
            t.lat, t.lon = lat / 1e7, lon / 1e7
        if isinstance(gp.get("relative_alt"), (int, float)):
            t.rel_alt_m = gp["relative_alt"] / 1000
        hdg = gp.get("hdg")
        if isinstance(hdg, int) and hdg != 65535:
            t.heading_deg = hdg / 100
    hud = _fresh(snap, "VFR_HUD")
    if hud:
        if isinstance(hud.get("groundspeed"), (int, float)):
            t.groundspeed_ms = float(hud["groundspeed"])
        if isinstance(hud.get("climb"), (int, float)):
            t.climb_ms = float(hud["climb"])
        if t.heading_deg is None and isinstance(hud.get("heading"), (int, float)):
            t.heading_deg = float(hud["heading"])
    ss = _fresh(snap, "SYS_STATUS")
    if ss:
        b = P.battery_from_sys_status(ss)
        t.batt_v = b.get("voltage_v")
        t.batt_a = b.get("current_a")
        t.batt_pct = b.get("remaining_pct")
    bs = _fresh(snap, "BATTERY_STATUS")
    if bs:
        b = P.battery_from_battery_status(bs)
        t.batt_v = t.batt_v if t.batt_v is not None else b.get("voltage_v")
        t.batt_pct = t.batt_pct if t.batt_pct is not None else b.get("remaining_pct")
    g = _fresh(snap, "GPS_RAW_INT")
    if g:
        d = P.gps_raw(g)
        t.gps_fix = d.get("fix_type")
        t.satellites = d.get("satellites")
    e = _fresh(snap, "EKF_STATUS_REPORT")
    if e and isinstance(e.get("flags"), int):
        t.ekf_flags = e["flags"]
    ext = _fresh(snap, "EXTENDED_SYS_STATE", 5.0)
    if ext and isinstance(ext.get("landed_state"), int):
        t.landed_state = ext["landed_state"] or None
    return t
