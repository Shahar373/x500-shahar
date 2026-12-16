"""Laptop side of the LoRa backup link: verify Pi packets, send signed requests/commands.

Observation keys (all with the store's origin, live or simulation):

* ``mesh.radio``  - state of the local T-Echo (serial API)
* ``mesh.telem``  - last authenticated telemetry from the Pi (+ RSSI/SNR/hops)
* ``mesh.stats``  - counters: received, lost (sequence gaps), bad tags, ...
* ``mesh.cmd``    - the last command and its progress/results
* ``mesh.admin``  - the last T-Echo shutdown request (Meshtastic admin, not x500-mesh)

Nothing here reaches MAVLink on the laptop. A command is a signed LoRa packet;
the Pi decides, executes and answers.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable

from ..core.mesh import proto
from ..core.mesh import telem as telem_mod
from ..core.observations import ObservationStore
from ..core.session import SessionLog
from . import meshtastic as mt

log = logging.getLogger(__name__)


class MeshGround:
    def __init__(self, store: ObservationStore, session: SessionLog, *, key: bytes | None,
                 radio_factory: Callable[..., object], channel: int = 0, dest: int = mt.BROADCAST,
                 peer: int | None = None, counter: proto.Counter | None = None,
                 on_counter: Callable[[int], None] | None = None, on_text: Callable[[dict], None] | None = None,
                 max_telem_age_for_command_s: float = 45.0, source: str = "LoRa"):
        self.store = store
        self.session = session
        self.key = key
        self.radio_factory = radio_factory
        self.channel = channel
        self.dest = dest
        self.peer = peer
        self.counter = counter or proto.Counter()
        self.on_counter = on_counter
        self.on_text = on_text
        self.max_telem_age = max_telem_age_for_command_s
        self.source = source
        self.radio = None
        self._lock = threading.Lock()
        self.pi_sid: int | None = None
        self.pi_seq = 0
        self.stats = {"rx": 0, "telem": 0, "lost": 0, "bad_tag": 0, "no_key": 0, "foreign": 0, "duplicates": 0,
                      "old_session": 0, "pi_restarts": 0, "status_requests": 0, "commands": 0}
        self._status_req: dict[int, float] = {}
        self._cmd: dict | None = None
        self._radio_state: str | None = None
        self._admin: dict | None = None
        self.admin_timeout_s = 45.0
        self.shutdown_delay_s = 5
        self.local_fallback_s = 4.0

    # ------------------------------------------------------------------
    def _put(self, key, value) -> None:
        self.store.put(key, value, self.source, simulated=self.store.simulated)

    def start(self) -> None:
        self._put("mesh.stats", dict(self.stats))
        self._put("mesh.radio", {"state": "connecting"})
        self.radio = self.radio_factory(on_packet=self._on_packet, on_status=self._on_status,
                                        on_routing=self._on_routing, on_admin=self._on_admin)
        self.radio.start()

    def stop(self) -> None:
        r, self.radio = self.radio, None
        if r is not None:
            r.stop()
        try:
            self._put("mesh.radio", {"state": "stopped"})
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ incoming
    def _on_status(self, st: dict) -> None:
        self._put("mesh.radio", dict(st))
        if st.get("state") == self._radio_state:
            return                      # log transitions only (a missing radio retries every few seconds)
        self._radio_state = st.get("state")
        if st.get("state") == "ready":
            self.session.event("info", "lora", f"מכשיר ה-LoRa מוכן ({st.get('my_node_str')})")
        elif st.get("state") in ("failed", "lost") and st.get("error"):
            self.session.event("warning", "lora", f"מכשיר ה-LoRa: {st.get('error')}")

    def _publish_stats(self) -> None:
        self._put("mesh.stats", dict(self.stats))

    def _on_packet(self, p: mt.RxPacket) -> None:
        if not proto.is_ours(p.payload):
            return
        if self.peer is not None and p.from_node != self.peer:
            self.stats["foreign"] += 1
            self._publish_stats()
            return
        if self.key is None:
            self.stats["no_key"] += 1
            self._publish_stats()
            return
        try:
            pkt = proto.unpack(self.key, p.payload)
        except proto.BadTag:
            self.stats["bad_tag"] += 1
            self._publish_stats()
            return
        except proto.ProtoError:
            return
        if pkt.ptype not in proto.FROM_PI:
            return
        with self._lock:
            if self.pi_sid is not None and pkt.sid < self.pi_sid:
                # x500-mesh session ids only increase: this is a packet replayed from an older session.
                self.stats["old_session"] += 1
                self._publish_stats()
                return
            if pkt.sid != self.pi_sid:
                if self.pi_sid is not None:
                    self.stats["pi_restarts"] += 1
                    self.session.event("warning", "lora", "x500-mesh ב-Pi הופעל מחדש (סשן חדש)")
                self.pi_sid, self.pi_seq = pkt.sid, pkt.seq
            elif pkt.seq <= self.pi_seq:
                self.stats["duplicates"] += 1
                self._publish_stats()
                return
            else:
                self.stats["lost"] += pkt.seq - self.pi_seq - 1
                self.pi_seq = pkt.seq
        self.stats["rx"] += 1
        radio = {"from": mt.node_str(p.from_node), "rssi": p.rx_rssi, "snr": p.rx_snr, "hops": p.hops}
        try:
            if pkt.ptype == proto.T_TELEM:
                self._telem(pkt, radio)
            elif pkt.ptype == proto.T_TEXT:
                sev, text = proto.decode_text(pkt.body)
                if self.on_text:
                    from ..core.mav import constants as C
                    self.on_text({"t_wall": time.time(), "t_mono": time.monotonic(), "chunked": False,
                                  "severity": sev, "severity_name": C.SEVERITY_NAMES.get(sev, str(sev)),
                                  "text": text, "source": "LoRa"})
            elif pkt.ptype == proto.T_CMD_RESULT:
                self._result(proto.decode_result(pkt.body))
        except proto.ProtoError as e:
            log.warning("bad LoRa packet body: %s", e)
        self._publish_stats()

    def _telem(self, pkt: proto.Packet, radio: dict) -> None:
        t = proto.decode_telem(pkt.body)
        self.stats["telem"] += 1
        rtt = None
        if t.reply_to and t.reply_to in self._status_req:
            rtt = round(time.monotonic() - self._status_req.pop(t.reply_to), 2)
        self._put("mesh.telem", {**t.to_dict(), "radio": radio, "pi_sid": pkt.sid, "pi_seq": pkt.seq,
                                 "status_rtt_s": rtt})

    def _result(self, r: proto.CmdResult) -> None:
        with self._lock:
            c = self._cmd
            if c is None or c["counter"] != r.ref_counter:
                return
            c["results"].append({**r.to_dict(), "t_wall": time.time()})
            c["state"] = r.result_name if r.final else "executing"
            c["final"] = r.final
            snapshot = dict(c, results=list(c["results"]))
        self._put("mesh.cmd", snapshot)
        lvl = "info" if r.result in (proto.R_OK, proto.R_RECEIVED, proto.R_SIMULATED) else "warning"
        self.session.event(lvl, "lora", f"פקודה {c['cmd_name']}: {r.result_name} {r.text}".strip())

    def _on_routing(self, request_id: int, err: int) -> None:
        if self._admin_routing(request_id, err):
            return
        with self._lock:
            c = self._cmd
            if c is None or c.get("packet_id") != request_id:
                return
            c["radio_ack"] = mt.ROUTING_ERRORS.get(err, str(err))
            snapshot = dict(c, results=list(c["results"]))
        self._put("mesh.cmd", snapshot)

    # ------------------------------------------------------------------ outgoing
    def _next_counter(self) -> int:
        n = self.counter.next()
        if self.on_counter:
            try:
                self.on_counter(n)
            except Exception:  # noqa: BLE001
                log.exception("could not persist the LoRa counter")
        return n

    def _send(self, ptype: int, body: bytes, want_ack: bool) -> tuple[int, int]:
        if self.key is None:
            raise RuntimeError("לא הוגדר מפתח LoRa (הגדרות → LoRa)")
        r = self.radio
        if r is None or not r.ready:
            raise RuntimeError("מכשיר ה-LoRa לא מוכן")
        counter = self._next_counter()
        pkt = proto.pack(self.key, ptype, proto.new_session_id(), counter, body)
        pid = r.send_private(pkt, to=self.dest, channel=self.channel, want_ack=want_ack)
        return counter, pid

    def request_status(self) -> int:
        counter, _ = self._send(proto.T_STATUS_REQ, b"", want_ack=False)
        self._status_req[counter] = time.monotonic()
        while len(self._status_req) > 20:
            self._status_req.pop(next(iter(self._status_req)))
        self.stats["status_requests"] += 1
        self._publish_stats()
        return counter

    def command_ready(self) -> str | None:
        """None when a command may be sent, else the reason (Hebrew)."""
        if self.key is None:
            return "לא הוגדר מפתח LoRa"
        if self.radio is None or not self.radio.ready:
            return "מכשיר ה-LoRa לא מוכן"
        o = self.store.get("mesh.telem")
        if o is None:
            return "לא התקבלה עדיין טלמטריה מה-Pi דרך LoRa"
        age = time.monotonic() - o.t_mono
        if age > self.max_telem_age:
            return f"הטלמטריה האחרונה ישנה ({age:.0f}s). בקש סטטוס ונסה שוב"
        if not o.value.get("commands_enabled"):
            return "פקודות מושבתות ב-Pi (MESH_COMMANDS=0)"
        with self._lock:
            # Short guard against a double click only. A lost result must never block an urgent
            # command for long; if the Pi is still busy it answers BUSY.
            if self._cmd is not None and not self._cmd.get("final") and time.time() - self._cmd["sent_wall"] < 5:
                return "פקודה קודמת נשלחה לפני פחות מ-5 שניות"
        return None

    def send_command(self, cmd: int, alt_m: float | None = None) -> int:
        why = self.command_ready()
        if why:
            raise RuntimeError(why)
        if cmd not in proto.COMMANDS:
            raise ValueError(f"unknown command {cmd}")
        arg = 0
        if cmd in proto.COMMANDS_WITH_ALT:
            if alt_m is None:
                raise ValueError("altitude required")
            o = self.store.get("mesh.telem")
            lo, hi = o.value.get("alt_min_m"), o.value.get("alt_max_m")
            if lo is not None and hi is not None and not lo <= alt_m <= hi:
                raise ValueError(f"הגובה {alt_m:g} מ' מחוץ לטווח שמוגדר ב-Pi ({lo:g}-{hi:g} מ')")
            arg = int(round(alt_m * 100))
        o = self.store.get("mesh.telem")
        c = proto.Command(cmd, arg, o.value["pi_sid"], o.value["pi_seq"])
        counter, pid = self._send(proto.T_COMMAND, proto.encode_command(c), want_ack=True)
        entry = {"counter": counter, "cmd": cmd, "cmd_name": c.name, "alt_m": alt_m, "sent_wall": time.time(),
                 "packet_id": pid, "radio_ack": None, "state": "sent", "final": False, "results": []}
        with self._lock:
            self._cmd = entry
        self._put("mesh.cmd", dict(entry, results=[]))
        self.stats["commands"] += 1
        self._publish_stats()
        self.session.event("warning", "lora",
                           f"נשלחה פקודה דרך LoRa: {c.name}" + (f" {alt_m:g}m" if alt_m is not None else ""))
        return counter


    # ------------------------------------------------------------------ T-Echo shutdown (Meshtastic admin)
    # Remote: ask the drone's T-Echo for an admin session key, then send shutdown_seconds with it. The
    # drone unit obeys only if the laptop T-Echo's public key is in its security.admin_key list.
    # Local: the T-Echo on this laptop's serial port always obeys its own serial client.
    def shutdown_target_node(self, target: str) -> int | None:
        if target == "remote":
            return None if self.dest == mt.BROADCAST else self.dest
        return getattr(self.radio, "my_node", None)

    def shutdown_ready(self, target: str) -> str | None:
        r = self.radio
        if r is None or not r.ready:
            return "מכשיר ה-LoRa במחשב לא מוכן"
        if self.shutdown_target_node(target) is None:
            return ("לא הוגדר יעד LoRa (הגדרות → LoRa → יעד) - צריך את מזהה ה-T-Echo ברחפן" if target == "remote"
                    else "מזהה ה-T-Echo המקומי עוד לא ידוע")
        with self._lock:
            a = self._admin
            if a is not None and not a.get("final"):
                return "בקשת כיבוי קודמת עדיין בתהליך"
        return None

    def shutdown(self, targets: tuple[str, ...]) -> None:
        """Shut down T-Echos in order ('remote' then 'local'). A failed step stops the rest."""
        if not targets or any(t not in ("remote", "local") for t in targets):
            raise ValueError(f"bad shutdown targets {targets!r}")
        why = self.shutdown_ready(targets[0])
        if why:
            raise RuntimeError(why)
        with self._lock:
            self._admin = {"queue": list(targets[1:]), "history": []}
        self._admin_start(targets[0])

    def _admin_snapshot(self) -> dict:
        a = self._admin or {}
        return {k: v for k, v in a.items() if k not in ("passkey", "queue", "timer")} | {
            "pending": list(a.get("queue") or [])}

    def _admin_publish(self) -> None:
        with self._lock:
            snap = self._admin_snapshot()
        self._put("mesh.admin", snap)

    def _admin_start(self, target: str) -> None:
        node = self.shutdown_target_node(target)
        name = "T-Echo ברחפן" if target == "remote" else "T-Echo במחשב"
        with self._lock:
            a = self._admin
            gen = a.get("gen", 0) + 1
            a.update(target=target, target_name=name, node=mt.node_str(node), node_num=node, state="requesting_key",
                     final=False, error=None, started_wall=time.time(), key_pid=None, shutdown_pid=None,
                     passkey=None, gen=gen)
        self._admin_publish()
        self.session.event("warning", "lora", f"מבקש לכבות את ה-{name} ({mt.node_str(node)})")
        timers = [threading.Timer(self.admin_timeout_s, self._admin_timeout, args=(gen,))]
        if target == "local":
            timers.append(threading.Timer(self.local_fallback_s, self._admin_local_fallback, args=(gen,)))
        for t in timers:
            t.daemon = True
            t.start()
        try:
            pid = self.radio.send_admin(mt.encode_admin_session_key_request(), to=node)
        except (ConnectionError, OSError, AttributeError) as e:
            self._admin_finish(False, f"השליחה נכשלה: {e}")
            return
        with self._lock:
            if self._admin is a and a["state"] == "requesting_key" and a["key_pid"] is None:
                a["key_pid"] = pid

    def _on_admin(self, p: mt.RxPacket) -> None:
        passkey = mt.decode_admin_passkey(p.payload)
        with self._lock:
            a = self._admin
            if a is None or a.get("final") or a.get("state") != "requesting_key" or passkey is None:
                return
            if p.from_node != a.get("node_num") and not (p.request_id and p.request_id == a.get("key_pid")):
                return
        self._admin_send_shutdown(a, passkey)

    def _admin_local_fallback(self, gen: int) -> None:
        # The local serial client is trusted by the firmware; if no session key came back, send without one.
        with self._lock:
            a = self._admin
            if a is None or a.get("final") or a.get("gen") != gen or a.get("state") != "requesting_key":
                return
        self._admin_send_shutdown(a, None)

    def _admin_send_shutdown(self, a: dict, passkey: bytes | None) -> None:
        with self._lock:
            if self._admin is not a or a.get("final") or a.get("state") != "requesting_key":
                return
            a["state"] = "sending_shutdown"
            node = a["node_num"]
        self._admin_publish()
        try:
            pid = self.radio.send_admin(mt.encode_admin_shutdown(self.shutdown_delay_s, passkey), to=node)
        except (ConnectionError, OSError, AttributeError) as e:
            self._admin_finish(False, f"שליחת פקודת הכיבוי נכשלה: {e}")
            return
        with self._lock:
            if self._admin is not a or a.get("final"):
                return
            a["shutdown_pid"] = pid
            local = a["target"] == "local"
        if local:
            # The local node does not acknowledge its own serial client; the frame is on the device.
            self._admin_finish(True, f"נשלח. המכשיר יכבה בעוד {self.shutdown_delay_s} שניות")

    def _admin_routing(self, request_id: int, err: int) -> bool:
        with self._lock:
            a = self._admin
            if a is None or a.get("final") or request_id not in (a.get("key_pid"), a.get("shutdown_pid")):
                return False
            is_shutdown = request_id == a.get("shutdown_pid")
        if err != 0:
            self._admin_finish(False, _admin_error_text(err))
        elif is_shutdown:
            self._admin_finish(True, f"אושר. יכבה בעוד {self.shutdown_delay_s} שניות")
        return True

    def _admin_timeout(self, gen: int) -> None:
        with self._lock:
            a = self._admin
            if a is None or a.get("final") or a.get("gen") != gen:
                return
            stage = a.get("state")
        self._admin_finish(False, "לא התקבלה תשובה מה-T-Echo ברחפן (כבוי, מחוץ לטווח, או שלא מכיר את המפתח הציבורי של המחשב)"
                           if stage == "requesting_key" else "לא התקבל אישור לפקודת הכיבוי (ייתכן שהמכשיר כבר כבה)")

    def _admin_finish(self, ok: bool, text: str) -> None:
        with self._lock:
            a = self._admin
            if a is None or a.get("final"):
                return
            a.update(state="done" if ok else "failed", final=True, error=None if ok else text, result=text,
                     passkey=None)
            a["history"] = a.get("history", []) + [{"target": a["target"], "ok": ok, "text": text}]
            nxt = a["queue"].pop(0) if ok and a.get("queue") else None
            if not ok:
                a["queue"] = []
            name = a["target_name"]
        self.session.event("info" if ok else "warning", "lora", f"כיבוי {name}: {text}")
        self._admin_publish()
        if nxt:
            why = self.shutdown_ready(nxt)
            if why:
                with self._lock:
                    a["history"].append({"target": nxt, "ok": False, "text": why})
                self._admin_publish()
                return
            self._admin_start(nxt)


def _admin_error_text(err: int) -> str:
    name = mt.ROUTING_ERRORS.get(err, str(err))
    hint = {
        33: "ה-T-Echo ברחפן סירב: המפתח הציבורי של המחשב לא מוגדר אצלו כ-admin_key",
        37: "ה-T-Echo ברחפן סירב: המפתח הציבורי של המחשב לא מוגדר אצלו כ-admin_key",
        35: "ה-T-Echo במחשב לא מכיר את המפתח הציבורי של היעד (חכה שיופיע ברשימת הצמתים ונסה שוב)",
        34: "הצפנת PKI נכשלה",
        36: "מפתח הסשן פג או שגוי - נסה שוב",
        39: "ה-T-Echo במחשב לא מכיר את המפתח הציבורי של היעד",
        3: "אין אישור מסירה (מחוץ לטווח או כבוי)",
        5: "אין אישור מסירה (מחוץ לטווח או כבוי)",
        9: "מגבלת duty cycle - נסה שוב בעוד דקה",
    }.get(err)
    return f"{hint} ({name})" if hint else f"נכשל ({name})"


# ---------------------------------------------------------------------------- simulation
class SimMeshRadio:
    """Stands in for the laptop's T-Echo AND the Pi's x500-mesh in simulation mode.

    It signs telemetry built from the simulated vehicle with the same code the Pi
    uses, and answers commands with SIMULATED (nothing is executed). Everything
    still goes through MeshGround's verification path.
    """

    my_node = 0x51A0001

    def __init__(self, store: ObservationStore, key: bytes, *, on_packet, on_status, on_routing=None,
                 on_admin=None, interval_s: float = 5.0):
        if not store.simulated:
            raise ValueError("SimMeshRadio requires a simulation store")
        self.store = store
        self.key = key
        self.on_packet = on_packet
        self.on_status = on_status
        self.on_routing = on_routing
        self.on_admin = on_admin
        self.admin_log: list[dict] = []
        self._calls: list[tuple[float, Callable[[], None]]] = []
        self.interval_s = interval_s
        self.state = "stopped"
        self.sid = proto.new_session_id()
        self.seq = 0
        self.last_counter = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._pending: list[tuple[float, int, bytes]] = []
        self._lock = threading.Lock()

    @property
    def ready(self) -> bool:
        return self.state == "ready"

    def status(self) -> dict:
        return {"state": self.state, "my_node": 0x51A0001, "my_node_str": "!051a0001 (SIM)",
                "firmware": "SIM", "error": None, "port": "SIM"}

    def start(self) -> None:
        self.state = "ready"
        self.on_status(self.status())
        self._thread = threading.Thread(target=self._run, name="sim-mesh", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(2)
        self.state = "stopped"

    def _emit(self, ptype: int, body: bytes) -> None:
        self.seq += 1
        payload = proto.pack(self.key, ptype, self.sid, self.seq, body)
        self.on_packet(mt.RxPacket(0x51A0002, 0x51A0001, 0, mt.PORT_PRIVATE, payload, self.seq, None,
                                   6.5, -92, 3, 3))

    def _telem(self, reply_to: int = 0) -> None:
        t = telem_mod.build(self.store.snapshot(), lte=2, tailscale_up=True, pi_temp_c=52.0,
                            commands_enabled=True, reply_to=reply_to)
        t.alt_min_m, t.alt_max_m = 2, 30
        self._emit(proto.T_TELEM, proto.encode_telem(t))

    def send_private(self, payload: bytes, *, to: int = mt.BROADCAST, channel: int = 0,
                     want_ack: bool = False) -> int:
        pid = int(time.monotonic() * 1000) & 0xFFFFFFFF or 1
        with self._lock:
            self._pending.append((time.monotonic() + 1.5, pid, payload))
        return pid

    def send_admin(self, admin: bytes, *, to: int, channel: int = 0) -> int:
        """Answers like a T-Echo whose admin_key holds our public key. Nothing is switched off."""
        pid = (int(time.monotonic() * 1000) + 7) & 0xFFFFFFFF or 1
        f = mt.parse_fields(admin)
        self.admin_log.append({"to": to, "fields": sorted(f)})
        due = time.monotonic() + 1.0
        if 5 in f and self.on_admin:
            reply = mt.RxPacket(to, self.my_node, 0, mt.PORT_ADMIN, mt.f_bytes(101, b"SIM-passkey-0001"),
                                None, pid, 6.5, -92, 3, 3)
            cb = self.on_admin
            with self._lock:
                self._calls.append((due, lambda: cb(reply)))
        elif 98 in f and self.on_routing and to != self.my_node:
            cb = self.on_routing
            with self._lock:
                self._calls.append((due, lambda: cb(pid, 0)))
        return pid

    def _deliver(self, pid: int, payload: bytes) -> None:
        try:
            pkt = proto.unpack(self.key, payload)
        except proto.ProtoError:
            return
        if pkt.seq <= self.last_counter:
            return
        self.last_counter = pkt.seq
        if self.on_routing:
            self.on_routing(pid, 0)
        if pkt.ptype == proto.T_STATUS_REQ:
            self._telem(reply_to=pkt.seq)
        elif pkt.ptype == proto.T_COMMAND:
            c = proto.decode_command(pkt.body)
            self._emit(proto.T_CMD_RESULT, proto.encode_result(
                proto.CmdResult(pkt.seq, c.cmd, proto.R_RECEIVED, None, "SIM")))
            self._emit(proto.T_CMD_RESULT, proto.encode_result(
                proto.CmdResult(pkt.seq, c.cmd, proto.R_SIMULATED, None, "סימולציה - לא בוצע דבר")))

    def _run(self) -> None:
        last = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            if now - last >= self.interval_s:
                last = now
                self._telem()
            with self._lock:
                due = [x for x in self._pending if x[0] <= now]
                self._pending = [x for x in self._pending if x[0] > now]
                calls = [c for t, c in self._calls if t <= now]
                self._calls = [x for x in self._calls if x[0] > now]
            for _, pid, payload in due:
                self._deliver(pid, payload)
            for c in calls:
                c()
            self._stop.wait(0.2)
