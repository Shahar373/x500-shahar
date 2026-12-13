"""Vehicle state as relayed over the LoRa backup link (LoRa-only connection mode).

In LoRa-only mode there is no SSH and no MAVLink on this computer, so the usual
checks have no evidence. These checks read the signed, reduced telemetry that
x500-mesh on the Pi sends (``mesh.telem``) and reuse the thresholds of the
corresponding full checks from the profile, so there is one source of policy.

They are never critical, and the evaluator marks every other check not
applicable in this mode: the overall result therefore cannot be "passed".
Outside LoRa-only mode they are not applicable (the full checks cover the same).
"""

from __future__ import annotations

from ..mav import constants as C
from ..status import Status
from .base import R, Unavailable, check, ltr, num

LANDED_HE = {0: "לא ידוע", 1: "על הקרקע", 2: "באוויר", 3: "בהמראה", 4: "בנחיתה"}
LIMITATION = ("מבוסס על טלמטריה מצומצמת דרך LoRa (חבילה כל 10-30 שניות), לא על MAVLink מלא. "
              "זו תמונת מצב לגיבוי - לא בדיקה לפני טיסה.")


def _telem(ctx, cfg, what: str) -> tuple[dict, float, str]:
    """The latest LoRa telemetry, or Unavailable / NOT_APPLICABLE."""
    src = ctx.src(f"LoRa · x500-mesh ({what})")
    if ctx.drone.evaluator != "lora_only":
        raise Unavailable(R(Status.NOT_APPLICABLE, "פעיל רק בחיבור 'LoRa בלבד'. בחיבור מלא הבדיקות הרגילות מכסות זאת.",
                            source=src))
    o = ctx.snap.get("mesh.telem")
    if o is None or not isinstance(o.value, dict):
        raise Unavailable(R(Status.UNKNOWN, "לא התקבלה טלמטריה חתומה מה-Pi דרך LoRa.", source=src,
                            limitations=LIMITATION, missing=("mesh.telem",)))
    age = o.age(ctx.snap.now_mono)
    stale = num(cfg.get("stale_s")) or ctx.drone.mesh_stale_after_s
    if age > stale:
        raise Unavailable(R(Status.UNKNOWN, f"הטלמטריה האחרונה דרך LoRa ישנה ({age:.0f}s, מותר עד {stale:g}s). "
                            "נתון ישן אינו נחשב תקין.", source=src, age_s=age, limitations=LIMITATION,
                            missing=("mesh.telem (stale)",)))
    return o.value, age, src


@check("lora.vehicle", "lora", "בקר טיסה (דרך LoRa)")
def lora_vehicle(ctx, cfg):
    t, age, src = _telem(ctx, cfg, "HEARTBEAT ב-Pi")
    mode = C.COPTER_MODES.get(t.get("custom_mode"), "?") if t.get("custom_mode") is not None else "?"
    armed = {True: "חמוש", False: "לא חמוש"}.get(t.get("armed"), "?")
    landed = LANDED_HE.get(t.get("landed_state") or 0, "?")
    observed = f"{ltr(mode)} · {armed} · {landed}"
    if t.get("pi_temp_c") is not None:
        observed += " · Pi " + ltr(format(t["pi_temp_c"], ".0f") + "°C")
    common = dict(observed=observed, expected="HEARTBEAT מבקר הטיסה ב-Pi", source=src, age_s=age,
                  limitations=LIMITATION, evidence={k: t.get(k) for k in ("armed", "custom_mode", "landed_state",
                                                                          "system_status", "hb_age_s")})
    if not t.get("vehicle_link"):
        return R(Status.FAIL, "ה-Pi מדווח שאין לו HEARTBEAT טרי מבקר הטיסה (mavlink-router / USB).", **common)
    return R(Status.PASS, "ה-Pi רואה את בקר הטיסה.", **common)


@check("lora.gps", "lora", "GPS (דרך LoRa)")
def lora_gps(ctx, cfg):
    t, age, src = _telem(ctx, cfg, "GPS_RAW_INT ב-Pi")
    fix = t.get("gps_fix")
    if fix is None:
        raise Unavailable(R(Status.UNKNOWN, "סוג קיבוע ה-GPS לא דווח.", source=src, age_s=age, limitations=LIMITATION))
    sats = t.get("satellites")
    observed = f"{ltr(C.GPS_FIX_NAMES.get(fix, fix))} · לוויינים {ltr(sats if sats is not None else '?')}"
    want = num(ctx.profile.check("gps.fix").get("min_fix_type"))
    if want is None:
        return R(Status.UNKNOWN, "לא הוגדר סוג קיבוע מינימלי (gps.fix בפרופיל).", observed=observed, source=src,
                 age_s=age, configured=False, limitations=LIMITATION)
    expected = f"≥ {ltr(C.GPS_FIX_NAMES.get(int(want), want))} (סף מ-gps.fix)"
    if fix >= want:
        return R(Status.PASS, "קיבוע GPS מספק.", observed=observed, expected=expected, source=src, age_s=age,
                 limitations=LIMITATION)
    return R(Status.FAIL, "אין קיבוע GPS מספק.", observed=observed, expected=expected, source=src, age_s=age,
             limitations=LIMITATION)


@check("lora.ekf", "lora", "EKF: דגלים (דרך LoRa)")
def lora_ekf(ctx, cfg):
    t, age, src = _telem(ctx, cfg, "EKF_STATUS_REPORT.flags ב-Pi")
    raw = t.get("ekf_flags")
    if raw is None:
        raise Unavailable(R(Status.UNKNOWN, "דגלי EKF לא דווחו.", source=src, age_s=age, limitations=LIMITATION))
    flags = {name: bool(int(raw) & bit) for name, bit in C.EKF_FLAGS.items()}
    full = ctx.profile.check("ekf.status")
    required = full.get("required_flags") or []
    forbidden = full.get("forbidden_flags") or []
    missing = [f for f in required if not flags.get(f)]
    bad = [f for f in forbidden if flags.get(f)]
    lim = LIMITATION + " השונויות של ה-EKF לא נשלחות ב-LoRa - נבדקים רק הדגלים."
    observed = "דגלים: " + ltr(", ".join(k for k, v in flags.items() if v) or "אין")
    expected = "נדרש: " + ltr(", ".join(required) or "—") + " (מ-ekf.status)"
    if missing or bad:
        parts = (["חסרים: " + ltr(", ".join(missing))] if missing else []) + \
                (["פעילים ולא רצויים: " + ltr(", ".join(bad))] if bad else [])
        return R(Status.FAIL, "מצב EKF לא מספק: " + "; ".join(parts), observed=observed, expected=expected,
                 source=src, age_s=age, limitations=lim, evidence={"flags_raw": raw})
    return R(Status.PASS, "דגלי ה-EKF הנדרשים פעילים.", observed=observed, expected=expected, source=src,
             age_s=age, limitations=lim, evidence={"flags_raw": raw})


@check("lora.battery", "lora", "סוללה (דרך LoRa)")
def lora_battery(ctx, cfg):
    t, age, src = _telem(ctx, cfg, "SYS_STATUS ב-Pi")
    v, pct, amps = t.get("batt_v"), t.get("batt_pct"), t.get("batt_a")
    if v is None and pct is None:
        raise Unavailable(R(Status.UNKNOWN, "מצב הסוללה לא דווח.", source=src, age_s=age, limitations=LIMITATION))
    observed = " · ".join(x for x in (f"{v:.2f} V" if v is not None else None,
                                      f"{pct}%" if pct is not None else None,
                                      f"{amps:.1f} A" if amps is not None else None) if x)
    observed = ltr(observed)
    batt = ctx.profile.battery or {}
    cells, min_cell = num(batt.get("cells")), num(batt.get("preflight_min_cell_v"))
    warn_pct = num(ctx.profile.check("batt.remaining").get("warn_pct"))
    lim = LIMITATION + (" ספי המתח של בקר הטיסה (BATT_LOW_VOLT) לא זמינים בלי MAVLink; "
                        "המתח נבדק מול מתח התא המינימלי בפרופיל.")
    problems, expected = [], []
    if v is not None and cells and min_cell:
        expected.append(f"≥ {cells * min_cell:.2f} V ({cells:g}S × {min_cell:g})")
        if v < cells * min_cell:
            problems.append("מתח נמוך מהמינימום בפרופיל")
    if pct is not None and warn_pct is not None:
        expected.append(f"≥ {warn_pct:g}%")
        if pct < warn_pct:
            problems.append("קיבולת נותרת נמוכה מהסף")
    common = dict(observed=observed, expected=" · ".join(expected) or None, source=src, age_s=age, limitations=lim)
    if problems:
        return R(Status.WARN, "; ".join(problems) + ".", **common)
    if not expected:
        return R(Status.UNKNOWN, "אין סף להשוואה (מספר תאים ומתח תא מינימלי בפרופיל, או warn_pct). הערך מוצג לידיעה.",
                 configured=False, **common)
    return R(Status.PASS, "הסוללה מעל הספים בפרופיל.", **common)


@check("lora.cellular", "lora", "סלולר ותחנת קרקע (כפי שה-Pi מדווח)")
def lora_cellular(ctx, cfg):
    t, age, src = _telem(ctx, cfg, "מצב הרשת ב-Pi")
    lte = {2: "LTE למעלה", 1: "LTE למטה"}.get(t.get("lte"), "LTE לא ידוע")
    ts = "Tailscale למעלה" if t.get("tailscale_up") else "Tailscale למטה"
    gcs = t.get("gcs_age_s")
    gcs_text = "לא נראה" if gcs is None else f"לפני {gcs}s"
    observed = f"{lte} · {ts} · Mission Planner: {ltr(gcs_text) if gcs is not None else gcs_text}"
    common = dict(observed=observed, expected="LTE ו-Tailscale למעלה", source=src, age_s=age, limitations=LIMITATION,
                  evidence={"lte": t.get("lte"), "tailscale_up": t.get("tailscale_up"), "gcs_age_s": gcs})
    if t.get("lte") == 2 and t.get("tailscale_up"):
        return R(Status.PASS, "הסלולר חזר לפי ה-Pi - אפשר לעבור לחיבור מלא.", **common)
    return R(Status.WARN, "הסלולר למטה לפי ה-Pi. רק קישור ה-LoRa זמין.", **common)
