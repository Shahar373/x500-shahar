"""LoRa (Meshtastic T-Echo) backup link tab: telemetry from the Pi and signed commands."""

from __future__ import annotations

import time

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtWidgets import (
    QDoubleSpinBox, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QMessageBox, QPushButton, QVBoxLayout, QWidget,
)

from ..core.checks.base import fmt_age
from ..core.mav import constants as C
from ..core.mesh import proto
from ..core.observations import Snapshot

LRI, PDI = "⁦", "⁩"


def _ltr(v) -> str:
    return f"{LRI}{v}{PDI}"


# What the Pi does for each command (shown in the confirmation dialog).
EXPLAIN = {
    proto.CMD_RTL: "מעבר למצב RTL: הרחפן חוזר לנקודת ההמראה בגובה RTL_ALT ונוחת.",
    proto.CMD_LAND: "מעבר למצב LAND: נחיתה במקום הנוכחי.",
    proto.CMD_BRAKE: "מעבר למצב BRAKE: עצירה מהירה וריחוף במקום.",
    proto.CMD_LOITER: "מעבר למצב LOITER: ריחוף במקום (דורש GPS).",
    proto.CMD_DISARM: "ניטרול מנועים. ה-Pi יסרב אם בקר הטיסה לא מדווח ON_GROUND. לעולם לא בכוח (force).",
    proto.CMD_ARM_TAKEOFF: "מעבר ל-GUIDED, חימוש (בלי לעקוף בדיקות Pre-arm) והמראה לגובה שנבחר. "
                           "ה-Pi יסרב אם הרחפן חמוש, לא על הקרקע, או בלי קיבוע GPS תלת-ממדי.",
    proto.CMD_SET_ALT: "מעבר ל-GUIDED, החזקת המיקום הנוכחי ושינוי גובה לגובה שנבחר. "
                       "אם הרחפן ב-RTL/AUTO - המשימה נעצרת. ה-Pi יסרב אם הרחפן לא באוויר.",
}
LABEL = {proto.CMD_RTL: "RTL", proto.CMD_LAND: "LAND", proto.CMD_BRAKE: "BRAKE", proto.CMD_LOITER: "LOITER",
         proto.CMD_DISARM: "DISARM (על הקרקע)", proto.CMD_ARM_TAKEOFF: "חימוש + המראה",
         proto.CMD_SET_ALT: "שנה גובה"}


def telem_summary(t: dict, age: float | None) -> str:
    mode = C.COPTER_MODES.get(t.get("custom_mode"), "?") if t.get("custom_mode") is not None else "?"
    armed = {True: "חמוש", False: "לא חמוש"}.get(t.get("armed"), "לא ידוע")
    alt = t.get("rel_alt_m")
    parts = [f"מצב {_ltr(mode)}", armed, f"גובה {_ltr(f'{alt:.1f} m') if alt is not None else '?'}",
             f"נחיתה {_ltr(proto.LANDED_NAMES.get(t.get('landed_state') or 0, '?'))}"]
    if age is not None:
        parts.append(f"גיל {fmt_age(age)}")
    return " · ".join(parts)


class MeshPanel(QWidget):
    status_requested = Signal()
    command_requested = Signal(int, float)   # cmd, altitude (m; 0 when not used)
    shutdown_requested = Signal(str)         # 'remote' | 'local' | 'both'

    FIELDS = [
        ("radio", "מכשיר LoRa במחשב"),
        ("rx", "חבילה אחרונה מה-Pi"),
        ("signal", "אות"),
        ("stats", "חבילות"),
        ("vehicle", "רחפן (דרך ה-Pi)"),
        ("mode", "מצב / חימוש / נחיתה"),
        ("pos", "מיקום"),
        ("alt", "גובה יחסי / מהירות / טיפוס"),
        ("batt", "סוללה"),
        ("gps", "GPS / EKF"),
        ("cell", "סלולר: LTE / Tailscale / Mission Planner"),
        ("pi", "Pi"),
        ("cmd", "פקודה אחרונה"),
        ("admin", "כיבוי T-Echo"),
    ]

    def __init__(self, parent=None):
        super().__init__(parent)
        grid = QGridLayout()
        grid.setColumnStretch(1, 1)
        self._vals: dict[str, QLabel] = {}
        for row, (key, title) in enumerate(self.FIELDS):
            t = QLabel(title)
            t.setStyleSheet("color:#5f6b7a")
            v = QLabel("—")
            v.setTextInteractionFlags(Qt.TextSelectableByMouse)
            v.setAlignment(Qt.AlignAbsolute | Qt.AlignRight | Qt.AlignVCenter)
            v.setWordWrap(True)
            v.setStyleSheet("font-weight:600")
            grid.addWidget(t, row, 0)
            grid.addWidget(v, row, 1)
            self._vals[key] = v

        self.alert = QLabel("")
        self.alert.setWordWrap(True)
        self.alert.setVisible(False)
        self.alert.setStyleSheet("background:#fdecea;color:#a31515;font-weight:700;padding:6px;border-radius:4px")
        self.btn_status = QPushButton("בקש סטטוס עכשיו")
        self.btn_status.clicked.connect(self.status_requested.emit)
        self.btn_copy = QPushButton("העתק מיקום")
        self.btn_copy.clicked.connect(self._copy_pos)
        self.btn_map = QPushButton("פתח מיקום במפה")
        self.btn_map.setToolTip("פותח את OpenStreetMap בדפדפן עם הקואורדינטות האחרונות")
        self.btn_map.clicked.connect(self._open_map)
        self._pos: tuple[float, float] | None = None

        box = QGroupBox("פקודות דרך LoRa (חתומות; ה-Pi בודק ומבצע)")
        bl = QGridLayout(box)
        self.cmd_buttons: dict[int, QPushButton] = {}
        for i, cmd in enumerate((proto.CMD_RTL, proto.CMD_LAND, proto.CMD_BRAKE, proto.CMD_LOITER,
                                 proto.CMD_DISARM)):
            b = QPushButton(LABEL[cmd])
            b.clicked.connect(lambda _=False, c=cmd: self.command_requested.emit(c, 0.0))
            bl.addWidget(b, i // 3, i % 3)
            self.cmd_buttons[cmd] = b
        self.alt = QDoubleSpinBox()
        self.alt.setRange(1.0, 120.0)
        self.alt.setSingleStep(1.0)
        self.alt.setValue(10.0)
        self.alt.setSuffix(" m")
        row = QHBoxLayout()
        row.addWidget(QLabel("גובה (יחסי לבית):"))
        row.addWidget(self.alt)
        for cmd in (proto.CMD_ARM_TAKEOFF, proto.CMD_SET_ALT):
            b = QPushButton(LABEL[cmd])
            b.clicked.connect(lambda _=False, c=cmd: self.command_requested.emit(c, float(self.alt.value())))
            row.addWidget(b)
            self.cmd_buttons[cmd] = b
        bl.addLayout(row, 2, 0, 1, 3)
        self.cmd_note = QLabel("")
        self.cmd_note.setWordWrap(True)
        self.cmd_note.setObjectName("disclaimer")
        bl.addWidget(self.cmd_note, 3, 0, 1, 3)

        sbox = QGroupBox("כיבוי מכשירי ה-LoRa (T-Echo)")
        sl = QGridLayout(sbox)
        self.shutdown_buttons: dict[str, QPushButton] = {}
        for i, (target, text, tip) in enumerate((
                ("remote", "כבה T-Echo ברחפן", "פקודת ניהול של Meshtastic. עובדת רק אם המפתח הציבורי של "
                                                "ה-T-Echo במחשב מוגדר כ-admin_key ב-T-Echo ברחפן"),
                ("local", "כבה T-Echo במחשב", "מכבה את המכשיר שמחובר ליציאה הטורית של המחשב"),
                ("both", "כבה את שניהם", "קודם את זה שברחפן, ואם אישר - את זה שבמחשב"))):
            b = QPushButton(text)
            b.setToolTip(tip)
            b.clicked.connect(lambda _=False, t=target: self.shutdown_requested.emit(t))
            sl.addWidget(b, 0, i)
            self.shutdown_buttons[target] = b
        self.shutdown_note = QLabel("")
        self.shutdown_note.setWordWrap(True)
        self.shutdown_note.setObjectName("disclaimer")
        sl.addWidget(self.shutdown_note, 1, 0, 1, 3)

        note = QLabel("גיבוי לתקשורת הסלולרית: LoRa מעביר טלמטריה מצומצמת (כל ~10 שניות) ופקודות בודדות, לא MAVLink מלא. "
                      "Mission Planner נשאר תחנת הקרקע הראשית. ערכים ישנים מסומנים באפור.")
        note.setObjectName("disclaimer")
        note.setWordWrap(True)
        lay = QVBoxLayout(self)
        lay.addWidget(self.alert)
        lay.addLayout(grid)
        btns = QHBoxLayout()
        btns.addWidget(self.btn_status)
        btns.addWidget(self.btn_copy)
        btns.addWidget(self.btn_map)
        lay.addLayout(btns)
        lay.addWidget(box)
        lay.addWidget(sbox)
        lay.addStretch(1)
        lay.addWidget(note)
        self.stale_s = 35.0

    def _copy_pos(self) -> None:
        if self._pos:
            QGuiApplication.clipboard().setText(f"{self._pos[0]:.7f}, {self._pos[1]:.7f}")

    def _open_map(self) -> None:
        if self._pos:
            lat, lon = self._pos
            QDesktopServices.openUrl(QUrl(f"https://www.openstreetmap.org/?mlat={lat:.7f}&mlon={lon:.7f}"
                                          f"#map=18/{lat:.7f}/{lon:.7f}"))

    def _set(self, key: str, text: str, stale: bool = False) -> None:
        lbl = self._vals[key]
        lbl.setText(text)
        lbl.setStyleSheet("font-weight:600;color:%s" % ("#9aa0a6" if stale else "#1d2330"))

    def set_commands_state(self, active: bool, why: str | None) -> None:
        self.btn_status.setEnabled(active)
        for b in self.cmd_buttons.values():
            b.setEnabled(why is None)
        self.cmd_note.setText("" if why is None else f"פקודות לא זמינות: {why}")

    def set_shutdown_state(self, why: dict[str, str | None]) -> None:
        for target, b in self.shutdown_buttons.items():
            b.setEnabled(why.get(target) is None)
        reasons = {w for w in why.values() if w}
        self.shutdown_note.setText("" if not reasons else "לא זמין: " + " · ".join(sorted(reasons)))

    def update_snapshot(self, snap: Snapshot, active: bool, configured: bool = True) -> None:
        now = snap.now_mono
        self.btn_copy.setEnabled(False)
        self.btn_map.setEnabled(False)
        if not active:
            for k, _ in self.FIELDS:
                self._set(k, "—")
            self._set("radio", "LoRa מוגדר - יופעל בלחיצה על 'התחבר'" if configured
                      else "LoRa לא מופעל (הגדרות → LoRa)")
            self.alert.setVisible(False)
            return
        r = snap.get("mesh.radio")
        if r and isinstance(r.value, dict):
            v = r.value
            txt = f"{_ltr(v.get('state'))} · {_ltr(v.get('port') or '?')} · node {_ltr(v.get('my_node_str') or '?')}"
            if v.get("error"):
                txt += f" · {v['error']}"
            self._set("radio", txt)
        else:
            self._set("radio", "לא מחובר")
        st = (snap.get("mesh.stats").value if snap.get("mesh.stats") else {}) or {}
        self._set("stats", f"טלמטריה {_ltr(st.get('telem', 0))} · אבדו {_ltr(st.get('lost', 0))} · "
                           f"חתימה שגויה {_ltr(st.get('bad_tag', 0))} · ללא מפתח {_ltr(st.get('no_key', 0))}")
        o = snap.get("mesh.telem")
        if o is None or not isinstance(o.value, dict):
            for k in ("rx", "signal", "vehicle", "mode", "pos", "alt", "batt", "gps", "cell", "pi"):
                self._set(k, "—")
            self._set("rx", "לא התקבלה טלמטריה")
            self.alert.setVisible(False)
        else:
            t = o.value
            age = o.age(now)
            stale = age > self.stale_s
            rad = t.get("radio") or {}
            self._set("rx", f"{fmt_age(age)} · {_ltr(rad.get('from') or '?')}"
                            + (f" · RTT לבקשה {_ltr(t['status_rtt_s'])}s" if t.get("status_rtt_s") else ""), stale)
            self._set("signal", f"RSSI {_ltr(rad.get('rssi'))} dBm · SNR {_ltr(rad.get('snr'))} dB · "
                                f"קפיצות {_ltr(rad.get('hops'))}", stale)
            hb = t.get("hb_age_s")
            self._set("vehicle", ("HEARTBEAT טרי" if t.get("vehicle_link") else "אין HEARTBEAT טרי ב-Pi")
                      + (f" ({hb:.1f}s)" if hb is not None else ""), stale)
            self._set("mode", telem_summary(t, None), stale)
            self._pos = (t["lat"], t["lon"]) if t.get("lat") is not None else self._pos
            self.btn_copy.setEnabled(self._pos is not None)
            self.btn_map.setEnabled(self._pos is not None)
            lo, hi = t.get("alt_min_m"), t.get("alt_max_m")
            if lo is not None and hi is not None:
                self.alt.setRange(float(lo), float(hi))
            # Cellular backup alert: LoRa is alive but the primary link looks down.
            gcs_age = t.get("gcs_age_s")
            cell_down = []
            if t.get("lte") == 1:
                cell_down.append("ממשק ה-LTE ב-Pi למטה")
            if gcs_age is not None and gcs_age > 10:
                cell_down.append(f"Mission Planner לא נראה ב-Pi כבר {gcs_age}s")
            if not t.get("vehicle_link"):
                cell_down.append("ה-Pi לא מקבל HEARTBEAT מבקר הטיסה")
            self.alert.setVisible(bool(cell_down) and not stale)
            self.alert.setText("⚠ " + " · ".join(cell_down) + " — LoRa הוא הקישור הפעיל" if cell_down else "")
            if t.get("lat") is not None:
                self._set("pos", _ltr(f"{t['lat']:.6f}, {t['lon']:.6f}")
                          + (f" · כיוון {_ltr(round(t['heading_deg']))}°" if t.get("heading_deg") is not None else ""),
                          stale)
            else:
                self._set("pos", "לא ידוע", stale)

            def f(v, unit, nd=1):
                return "?" if v is None else _ltr(f"{v:.{nd}f} {unit}")
            self._set("alt", f"{f(t.get('rel_alt_m'), 'm')} · {f(t.get('groundspeed_ms'), 'm/s')} · "
                             f"{f(t.get('climb_ms'), 'm/s')}", stale)
            self._set("batt", f"{f(t.get('batt_v'), 'V', 2)} · {f(t.get('batt_a'), 'A')} · "
                              f"{_ltr(str(t['batt_pct']) + '%') if t.get('batt_pct') is not None else '?'}", stale)
            fix = C.GPS_FIX_NAMES.get(t.get("gps_fix"), "?") if t.get("gps_fix") is not None else "?"
            ekf = t.get("ekf_flags")
            self._set("gps", f"{_ltr(fix)} · לוויינים {_ltr(t.get('satellites') if t.get('satellites') is not None else '?')}"
                             f" · EKF {_ltr(hex(ekf) if ekf is not None else '?')}", stale)
            gcs = t.get("gcs_age_s")
            self._set("cell", f"LTE {_ltr(proto.LTE_NAMES.get(t.get('lte'), '?'))} · Tailscale "
                              f"{'up' if t.get('tailscale_up') else 'down'} · Mission Planner "
                              + ("לא נראה" if gcs is None else f"נראה לפני {_ltr(gcs)}s"), stale)
            temp = t.get("pi_temp_c")
            self._set("pi", (f"{_ltr(f'{temp:.1f}°C')}" if temp is not None else "?")
                      + (" · פקודות מופעלות ב-Pi" if t.get("commands_enabled") else " · פקודות מושבתות ב-Pi")
                      + (f" · גובה מותר {_ltr(f'{lo:g}-{hi:g} m')}" if lo is not None and hi is not None else ""),
                      stale)
        c = snap.get("mesh.cmd")
        if c and isinstance(c.value, dict):
            v = c.value
            last = (v.get("results") or [{}])[-1]
            txt = f"{v.get('cmd_name')}" + (f" {v['alt_m']:g}m" if v.get("alt_m") else "") + f" · {v.get('state')}"
            if v.get("radio_ack"):
                txt += f" · מסירה ברדיו: {v['radio_ack']}"
            if last.get("text"):
                txt += f" · {last['text']}"
            txt += f" · נשלחה {time.strftime('%H:%M:%S', time.localtime(v.get('sent_wall', 0)))}"
            self._set("cmd", txt)
        else:
            self._set("cmd", "—")
        a = snap.get("mesh.admin")
        self._set("admin", admin_summary(a.value) if a and isinstance(a.value, dict) else "—")


ADMIN_STATES = {"requesting_key": "מבקש מפתח סשן", "sending_shutdown": "שולח פקודת כיבוי", "done": "בוצע",
                "failed": "נכשל"}


def admin_summary(v: dict) -> str:
    txt = f"{v.get('target_name', '?')} {_ltr(v.get('node') or '?')} · {ADMIN_STATES.get(v.get('state'), v.get('state'))}"
    if v.get("result"):
        txt += f" · {v['result']}"
    if v.get("pending"):
        txt += " · הבא בתור: T-Echo במחשב"
    for h in v.get("history") or []:
        if h.get("target") == "local" and v.get("target") != "local" and not h.get("ok"):
            txt += f" · T-Echo במחשב: {h.get('text')}"
    if v.get("started_wall"):
        txt += f" · {time.strftime('%H:%M:%S', time.localtime(v['started_wall']))}"
    return txt


def confirm_command(parent, cmd: int, alt_m: float, telem: dict | None, telem_age: float | None) -> bool:
    name = LABEL[cmd] + (f" ל-{alt_m:g} מ'" if cmd in proto.COMMANDS_WITH_ALT else "")
    now = telem_summary(telem, telem_age) if telem else "אין טלמטריה"
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Warning)
    box.setWindowTitle("אישור פקודה דרך LoRa")
    box.setText(f"לשלוח לרחפן את הפקודה: {name}?")
    box.setInformativeText(
        f"{EXPLAIN[cmd]}\n\nמצב ידוע אחרון (LoRa): {now}\n\n"
        "הפקודה נחתמת ונשלחת ל-Pi, שבודק את מצב הרחפן ומעביר אותה לבקר הטיסה. "
        "ההגעה עשויה לקחת כמה שניות. ודא שאין התנגשות עם פעולה ב-Mission Planner או בשלט.")
    send = box.addButton("שלח", QMessageBox.AcceptRole)
    cancel = box.addButton("ביטול", QMessageBox.RejectRole)
    box.setDefaultButton(cancel)
    box.exec()
    return box.clickedButton() is send


SHUTDOWN_TITLE = {"remote": "לכבות את ה-T-Echo ברחפן?", "local": "לכבות את ה-T-Echo במחשב?",
                  "both": "לכבות את שני מכשירי ה-T-Echo?"}


def confirm_shutdown(parent, target: str, telem: dict | None, telem_age: float | None, lora_only: bool) -> bool:
    lines = []
    if target in ("remote", "both"):
        now = telem_summary(telem, telem_age) if telem else "אין טלמטריה (ה-Pi כבוי או מחוץ לטווח)"
        lines.append(f"מצב ידוע אחרון (LoRa): {now}")
        lines.append("ה-T-Echo ברחפן יכבה תוך כמה שניות ולא יעלה שוב עד שילחצו על הכפתור שלו או שיחברו אותו "
                     "לחשמל מחדש. עד אז אין קישור LoRa לרחפן ו-x500-mesh ב-Pi ינסה להתחבר שוב בלי הצלחה.")
        lines.append("הפקודה נשלחת כפקודת ניהול של Meshtastic (מוצפנת למפתח הציבורי של היעד). "
                     "ה-T-Echo ברחפן יסרב אם המפתח הציבורי של ה-T-Echo במחשב לא מוגדר אצלו כ-admin_key.")
    if target in ("local", "both"):
        lines.append("ה-T-Echo במחשב יכבה, והאפליקציה תראה שהמכשיר התנתק עד שתדליק אותו שוב.")
    if lora_only:
        lines.append("⚠ אתה מחובר ב-LoRa בלבד: אחרי הכיבוי לא יהיה שום קישור לרחפן.")
    if telem is None or telem_age is None or telem_age > 60:
        if target in ("remote", "both"):
            lines.append("ודא בעיניים שהרחפן על הקרקע ולא חמוש - אין טלמטריה טרייה שמאשרת את זה.")
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Warning)
    box.setWindowTitle("כיבוי LoRa")
    box.setText(SHUTDOWN_TITLE[target])
    box.setInformativeText("\n\n".join(lines))
    ok = box.addButton("כבה", QMessageBox.AcceptRole)
    cancel = box.addButton("ביטול", QMessageBox.RejectRole)
    box.setDefaultButton(cancel)
    box.exec()
    return box.clickedButton() is ok
