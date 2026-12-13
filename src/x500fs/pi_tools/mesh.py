"""``x500-mesh``: LoRa (Meshtastic T-Echo) backup link on the Pi.

* Reads the vehicle through ONE extra mavlink-router client (default
  tcp:127.0.0.1:5760, sysid/compid 246/27), filtered to the selected vehicle
  exactly like the desktop app (shared :class:`MavIngest`). Never sends
  HEARTBEAT, so it can never keep ArduPilot's GCS failsafe from triggering.
* Sends a compact, HMAC-authenticated telemetry packet over LoRa every
  ``MESH_INTERVAL`` seconds, plus vehicle warnings (STATUSTEXT <= WARNING).
* Accepts, only when ``MESH_COMMANDS=1``, a closed list of commands signed by
  the laptop: RTL, LAND, BRAKE, LOITER, DISARM (on the ground only, never
  forced), ARM + TAKEOFF and SET_ALT within ``MESH_MIN_ALT..MESH_MAX_ALT``.
  Every packet is checked for authentication, replay (persistent counter),
  freshness (it must reference telemetry this process sent recently) and the
  vehicle state; every MAVLink message passes one allowlist (:func:`guard`).
* Never opens the Pixhawk's serial port: a ``MESH_PORT`` that resolves to the
  flight controller (``FC_BYID_GLOB``) is refused.
"""

from __future__ import annotations

import argparse
import glob
import logging
import os
import queue
import signal
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ..core.mav import constants as C
from ..core.mav import parse as P
from ..core.mesh import proto
from ..core.mesh import telem as telem_mod
from ..core.observations import ObservationStore
from ..core.session import SessionLog
from ..transport import meshtastic as mt
from . import conf as conf_mod

log = logging.getLogger("x500-mesh")

MAV_CMD_NAV_TAKEOFF = 22
MAV_CMD_DO_SET_MODE = 176
MAV_CMD_COMPONENT_ARM_DISARM = 400
MAV_FRAME_GLOBAL_RELATIVE_ALT_INT = 6
POS_ONLY_MASK = 0x0DF8          # ignore velocity, acceleration, yaw, yaw rate

MODE = {"GUIDED": 4, "LOITER": 5, "RTL": 6, "LAND": 9, "BRAKE": 17}
ALLOWED_MODES = frozenset(MODE.values())
LANDED_ON_GROUND, LANDED_IN_AIR = 1, 2

HB_FRESH_S = 3.0
ACK_TIMEOUT_S = 3.0
REQUEST_LIST = ["SYS_STATUS", "GPS_RAW_INT", "GLOBAL_POSITION_INT", "VFR_HUD", "EKF_STATUS_REPORT",
                "EXTENDED_SYS_STATE", "BATTERY_STATUS"]


class ForbiddenMessage(RuntimeError):
    pass


@dataclass(frozen=True)
class Limits:
    min_alt_m: float = 2.0
    max_alt_m: float = 30.0


def guard(msg, limits: Limits) -> None:
    """The only MAVLink messages the mesh service may send. Raises ForbiddenMessage otherwise."""
    mtype = msg.get_type()
    if mtype == "COMMAND_LONG":
        cmd = msg.command
        if cmd == C.MAV_CMD_REQUEST_MESSAGE:
            return
        if cmd == MAV_CMD_DO_SET_MODE:
            if int(msg.param1) != C.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED or int(msg.param2) not in ALLOWED_MODES \
                    or msg.param2 != int(msg.param2):
                raise ForbiddenMessage(f"refusing DO_SET_MODE {msg.param1}/{msg.param2}")
            return
        if cmd == MAV_CMD_COMPONENT_ARM_DISARM:
            if msg.param1 not in (0.0, 1.0) or msg.param2 != 0.0:
                raise ForbiddenMessage("refusing ARM_DISARM with force or invalid arguments")
            return
        if cmd == MAV_CMD_NAV_TAKEOFF:
            if not limits.min_alt_m <= msg.param7 <= limits.max_alt_m:
                raise ForbiddenMessage(f"refusing NAV_TAKEOFF to {msg.param7} m")
            return
        raise ForbiddenMessage(f"refusing COMMAND_LONG {cmd}")
    if mtype == "SET_POSITION_TARGET_GLOBAL_INT":
        if msg.coordinate_frame != MAV_FRAME_GLOBAL_RELATIVE_ALT_INT or msg.type_mask != POS_ONLY_MASK \
                or not limits.min_alt_m <= msg.alt <= limits.max_alt_m:
            raise ForbiddenMessage("refusing SET_POSITION_TARGET_GLOBAL_INT outside the altitude-change form")
        return
    raise ForbiddenMessage(f"refusing to send {mtype}")


# ---------------------------------------------------------------------------- vehicle
class _Writer:
    def __init__(self, stream):
        self.stream = stream

    def write(self, data: bytes) -> None:
        self.stream.send(data)


class VehicleLink:
    """mavlink-router client: vehicle-filtered state in an ObservationStore, guarded sending."""

    def __init__(self, stream_factory: Callable[[], object], *, sysid: int, compid: int, target_sysid: int,
                 limits: Limits, request_interval_s: float = 2.0,
                 on_text: Callable[[dict], None] | None = None):
        from ..transport.mav_ingest import MavIngest

        self.stream_factory = stream_factory
        self.store = ObservationStore(simulated=False)
        self.session = SessionLog()
        self.ingest = MavIngest(self.store, self.session, simulated=False, endpoint="mavlink-router",
                                target_sysid=target_sysid, my_sysid=sysid, my_compid=compid, on_text=on_text)
        self.sysid, self.compid = sysid, compid
        self.limits = limits
        self.request_interval_s = request_interval_s
        self.sent_log: list[tuple[str, int | None]] = []
        self._mav = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._stream = None

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="mesh-mavlink", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        s = self._stream
        if s:
            s.close()
        if self._thread:
            self._thread.join(3)

    @property
    def target(self) -> int:
        return self.ingest.target

    def snapshot(self):
        return self.store.snapshot()

    def send(self, msg) -> None:
        guard(msg, self.limits)
        with self._lock:
            if self._mav is None:
                raise ConnectionError("no MAVLink connection")
            self._mav.send(msg)
        self.sent_log.append((msg.get_type(), getattr(msg, "command", None)))
        del self.sent_log[:-500]

    def command(self, cmd: int, p1=0.0, p2=0.0, p3=0.0, p4=0.0, p5=0.0, p6=0.0, p7=0.0) -> float:
        if not self.target or self._mav is None:
            raise ConnectionError("vehicle not identified")
        msg = self._mav.command_long_encode(self.target, C.MAV_COMP_ID_AUTOPILOT1, cmd, 0,
                                            float(p1), float(p2), float(p3), float(p4), float(p5), float(p6),
                                            float(p7))
        t = time.monotonic()
        self.send(msg)
        return t

    def wait_ack(self, cmd: int, after: float, timeout: float = ACK_TIMEOUT_S) -> dict | None:
        return self.ingest.wait_ack(cmd, after, timeout, src=(self.target, C.MAV_COMP_ID_AUTOPILOT1))

    def position_target(self, lat_e7: int, lon_e7: int, alt_m: float) -> None:
        if not self.target or self._mav is None:
            raise ConnectionError("vehicle not identified")
        msg = self._mav.set_position_target_global_int_encode(
            0, self.target, C.MAV_COMP_ID_AUTOPILOT1, MAV_FRAME_GLOBAL_RELATIVE_ALT_INT, POS_ONLY_MASK,
            int(lat_e7), int(lon_e7), float(alt_m), 0, 0, 0, 0, 0, 0, 0, 0)
        self.send(msg)

    def _run(self) -> None:
        from pymavlink.dialects.v20 import ardupilotmega as mavlink2

        backoff = 1.0
        while not self._stop.is_set():
            self.ingest.publish_link(False, "connecting")
            try:
                stream = self.stream_factory()
            except Exception as e:  # noqa: BLE001
                self.ingest.publish_link(False, "failed", error=f"{type(e).__name__}: {e}")
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 10.0)
                continue
            self._stream = stream
            mav = mavlink2.MAVLink(_Writer(stream), srcSystem=self.sysid, srcComponent=self.compid)
            mav.robust_parsing = True
            with self._lock:
                self._mav = mav
            self.ingest.publish_link(True, "waiting_heartbeat")
            last_req = 0.0
            try:
                while not self._stop.is_set():
                    data = stream.recv(4096)
                    now = time.monotonic()
                    if data:
                        for m in mav.parse_buffer(data) or []:
                            try:
                                self.ingest.handle(m.to_dict(), m.get_srcSystem(), m.get_srcComponent(), now)
                            except Exception:  # noqa: BLE001
                                self.ingest.note_bad_packet()
                    if self.target and now - last_req >= self.request_interval_s:
                        last_req = now
                        for name in REQUEST_LIST:
                            self.command(C.MAV_CMD_REQUEST_MESSAGE, float(C.MSG_IDS[name]))
                    backoff = 1.0
            except ConnectionError as e:
                self.ingest.publish_link(False, "lost", error=str(e))
            except ForbiddenMessage:
                raise
            except Exception as e:  # noqa: BLE001
                log.exception("mavlink worker error")
                self.ingest.publish_link(False, "lost", error=str(e))
            finally:
                with self._lock:
                    self._mav = None
                stream.close()
                self._stream = None
            self._stop.wait(backoff)
            backoff = min(backoff * 2, 10.0)


# ---------------------------------------------------------------------------- commands
class CommandExecutor:
    """Runs one authenticated command against the vehicle, with state preconditions."""

    def __init__(self, vehicle, limits: Limits, *, wait_s: float = 3.0):
        self.v = vehicle
        self.limits = limits
        self.wait_s = wait_s

    # -- vehicle state ----------------------------------------------------
    def _msg(self, name: str, max_age: float) -> dict | None:
        snap = self.v.snapshot()
        o = snap.get(f"mav.msg.{name}")
        if o is None or not isinstance(o.value, dict) or o.age(snap.now_mono) > max_age:
            return None
        return o.value

    def _hb(self) -> dict:
        hb = self._msg("HEARTBEAT", HB_FRESH_S)
        if hb is None:
            raise _Refuse(proto.R_PRECONDITION, "no fresh vehicle HEARTBEAT on the Pi")
        return hb

    def _armed(self) -> bool:
        armed = P.is_armed(self._hb())
        if armed is None:
            raise _Refuse(proto.R_PRECONDITION, "armed state unknown")
        return armed

    def _landed(self) -> int | None:
        ext = self._msg("EXTENDED_SYS_STATE", HB_FRESH_S)
        ls = ext.get("landed_state") if ext else None
        return ls if isinstance(ls, int) and ls else None

    def _wait_hb(self, pred, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            hb = self._msg("HEARTBEAT", HB_FRESH_S)
            if hb is not None and pred(hb):
                return True
            time.sleep(0.1)
        return False

    def _cmd(self, cmd: int, *params) -> None:
        t = self.v.command(cmd, *params)
        ack = self.v.wait_ack(cmd, t, ACK_TIMEOUT_S)
        if ack is None:
            raise _Refuse(proto.R_NO_ACK, f"no COMMAND_ACK for command {cmd}")
        if ack["result"] != 0:
            raise _Refuse(proto.R_FC_REJECTED, f"command {cmd}: {ack['result_name']}", mav=ack["result"])

    def _set_mode(self, name: str) -> None:
        mode = MODE[name]
        if self._hb().get("custom_mode") == mode:
            return
        self._cmd(MAV_CMD_DO_SET_MODE, C.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, mode)
        if not self._wait_hb(lambda hb: hb.get("custom_mode") == mode, self.wait_s):
            raise _Refuse(proto.R_FC_REJECTED, f"mode change to {name} acknowledged but not reported in HEARTBEAT")

    def _prearm_reasons(self, since: float) -> str:
        """ArduPilot explains a refused arm in PreArm:/Arm: STATUSTEXT; forward the first ones."""
        time.sleep(0.3)
        ingest = getattr(self.v, "ingest", None)
        texts = ingest.prearm_since(since - 0.5) if ingest else []
        return (" · " + " | ".join(texts[:2])) if texts else ""

    def _alt(self, c: proto.Command) -> float:
        alt = c.arg / 100.0
        if not self.limits.min_alt_m <= alt <= self.limits.max_alt_m:
            raise _Refuse(proto.R_BAD_ARG, f"altitude {alt:g} m outside {self.limits.min_alt_m:g}"
                                           f"..{self.limits.max_alt_m:g} m (MESH_MIN_ALT/MESH_MAX_ALT)")
        return alt

    # -- entry point ------------------------------------------------------
    def execute(self, c: proto.Command, counter: int) -> proto.CmdResult:
        try:
            text = self._execute(c)
            return proto.CmdResult(counter, c.cmd, proto.R_OK, 0, text)
        except _Refuse as r:
            return proto.CmdResult(counter, c.cmd, r.code, r.mav, r.text)
        except ConnectionError as e:
            return proto.CmdResult(counter, c.cmd, proto.R_PRECONDITION, None, f"MAVLink: {e}")
        except ForbiddenMessage as e:
            log.error("allowlist refused a message: %s", e)
            return proto.CmdResult(counter, c.cmd, proto.R_INTERNAL, None, str(e))
        except Exception as e:  # noqa: BLE001
            log.exception("command failed")
            return proto.CmdResult(counter, c.cmd, proto.R_INTERNAL, None, f"{type(e).__name__}: {e}")

    def _execute(self, c: proto.Command) -> str:
        if c.cmd in (proto.CMD_RTL, proto.CMD_LAND, proto.CMD_BRAKE, proto.CMD_LOITER):
            if not self._armed():
                raise _Refuse(proto.R_PRECONDITION, "vehicle is not armed")
            name = proto.COMMANDS[c.cmd]
            self._set_mode(name)
            return f"mode {name}"
        if c.cmd == proto.CMD_DISARM:
            if not self._armed():
                return "already disarmed"
            if self._landed() != LANDED_ON_GROUND:
                raise _Refuse(proto.R_PRECONDITION, "vehicle does not report ON_GROUND (EXTENDED_SYS_STATE) - "
                                                    "disarm in the air is refused")
            self._cmd(MAV_CMD_COMPONENT_ARM_DISARM, 0, 0)
            if not self._wait_hb(lambda hb: P.is_armed(hb) is False, self.wait_s):
                raise _Refuse(proto.R_FC_REJECTED, "disarm acknowledged but HEARTBEAT still armed")
            return "disarmed"
        if c.cmd == proto.CMD_ARM_TAKEOFF:
            alt = self._alt(c)
            if self._armed():
                raise _Refuse(proto.R_PRECONDITION, "vehicle is already armed")
            if self._landed() != LANDED_ON_GROUND:
                raise _Refuse(proto.R_PRECONDITION, "vehicle does not report ON_GROUND (EXTENDED_SYS_STATE)")
            g = self._msg("GPS_RAW_INT", 5.0)
            fix = P.gps_raw(g).get("fix_type") if g else None
            if fix is None or fix < 3:
                raise _Refuse(proto.R_PRECONDITION, f"no 3D GPS fix (fix_type={fix})")
            self._set_mode("GUIDED")
            t_arm = time.monotonic()
            try:
                self._cmd(MAV_CMD_COMPONENT_ARM_DISARM, 1, 0)
            except _Refuse as r:
                raise _Refuse(r.code, r.text + self._prearm_reasons(t_arm), r.mav) from None
            if not self._wait_hb(lambda hb: P.is_armed(hb) is True, self.wait_s):
                raise _Refuse(proto.R_FC_REJECTED, "arm acknowledged but HEARTBEAT not armed")
            try:
                self._cmd(MAV_CMD_NAV_TAKEOFF, 0, 0, 0, 0, 0, 0, alt)
            except _Refuse as r:
                note = ""
                if self._landed() == LANDED_ON_GROUND:
                    try:
                        self._cmd(MAV_CMD_COMPONENT_ARM_DISARM, 0, 0)
                        note = "; disarmed again"
                    except _Refuse as r2:
                        note = f"; disarm after failed takeoff: {r2.text}"
                raise _Refuse(r.code, f"takeoff failed: {r.text}{note}", r.mav) from None
            return f"armed, takeoff to {alt:g} m"
        if c.cmd == proto.CMD_SET_ALT:
            alt = self._alt(c)
            if not self._armed():
                raise _Refuse(proto.R_PRECONDITION, "vehicle is not armed")
            if self._landed() != LANDED_IN_AIR:
                raise _Refuse(proto.R_PRECONDITION, "vehicle does not report IN_AIR (EXTENDED_SYS_STATE)")
            gp = self._msg("GLOBAL_POSITION_INT", 3.0)
            lat, lon = (gp or {}).get("lat"), (gp or {}).get("lon")
            if not isinstance(lat, int) or not isinstance(lon, int) or (lat, lon) == (0, 0):
                raise _Refuse(proto.R_PRECONDITION, "no fresh position (GLOBAL_POSITION_INT)")
            self._set_mode("GUIDED")
            self.v.position_target(lat, lon, alt)
            return f"GUIDED, hold position, target {alt:g} m (no ACK for this message: follow the altitude)"
        raise _Refuse(proto.R_BAD_ARG, f"unknown command {c.cmd}")


class _Refuse(Exception):
    def __init__(self, code: int, text: str, mav: int | None = None):
        super().__init__(text)
        self.code, self.text, self.mav = code, text, mav


# ---------------------------------------------------------------------------- anti-replay state
class CounterFile:
    """Highest accepted laptop counter, persisted before any action is taken."""

    def __init__(self, path: Path):
        self.path = Path(path)
        try:
            self.value = int(self.path.read_text().strip() or 0)
        except (OSError, ValueError):
            self.value = 0

    def accept(self, counter: int) -> bool:
        if counter <= self.value:
            return False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w") as f:
            f.write(str(counter))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        self.value = counter
        return True


def next_session_id(path: Path | None) -> int:
    """Increasing per start (persisted), never below wall-clock seconds: the laptop can reject
    packets replayed from an older x500-mesh session."""
    stored = 0
    if path is not None:
        try:
            stored = int(Path(path).read_text().strip() or 0)
        except (OSError, ValueError):
            stored = 0
    sid = max(stored + 1, int(time.time())) & 0xFFFFFFFF
    if path is not None:
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(str(sid))
        except OSError as e:
            log.warning("cannot persist the session id: %s", e)
    return sid


# ---------------------------------------------------------------------------- service
@dataclass
class MeshConfig:
    channel: int = 0
    dest: int = mt.BROADCAST
    peer: int | None = None              # accept laptop packets only from this radio (optional)
    interval_s: float = 10.0             # while armed (or vehicle state unknown)
    idle_interval_s: float = 30.0        # disarmed: saves airtime / duty cycle
    commands_enabled: bool = False
    telem_max_age_s: float = 60.0        # a command must reference telemetry sent within this window
    status_min_gap_s: float = 3.0
    text_min_gap_s: float = 4.0
    lte_if: str = "eth1"
    tailscale_if: str = "tailscale0"


class MeshPiService:
    def __init__(self, key: bytes, cfg: MeshConfig, vehicle, executor: CommandExecutor, counter: CounterFile,
                 *, sysfs_root: str = "/", session_file: Path | None = None, limits: Limits | None = None):
        self.key = key
        self.cfg = cfg
        self.v = vehicle
        self.executor = executor
        self.counter = counter
        self.limits = limits or executor.limits
        self.sysfs = Path(sysfs_root)
        self.sid = next_session_id(session_file)
        self.seq = 0
        self._tx_lock = threading.Lock()
        self.radio: mt.MeshRadio | None = None
        self.sent_telem: dict[int, float] = {}
        self.stats = {"rx": 0, "bad_tag": 0, "replay": 0, "commands": 0, "status_req": 0}
        self._texts: queue.Queue = queue.Queue(maxsize=5)
        self._cmds: queue.Queue = queue.Queue(maxsize=1)
        self._busy = threading.Event()
        self._last_status = 0.0
        self._last_armed: bool | None = None
        self._last_text = 0.0
        self._stop = threading.Event()

    # -- outgoing ---------------------------------------------------------
    def _send(self, ptype: int, body: bytes, want_ack: bool = False) -> int | None:
        """Called from the radio, command and main threads: the sequence number is taken under a
        lock and only consumed when the radio accepted the packet (no false 'lost' on the laptop)."""
        radio = self.radio
        if radio is None or not radio.ready:
            return None
        with self._tx_lock:
            seq = self.seq + 1
            pkt = proto.pack(self.key, ptype, self.sid, seq, body)
            try:
                radio.send_private(pkt, to=self.cfg.dest, channel=self.cfg.channel, want_ack=want_ack)
            except ConnectionError as e:
                log.warning("LoRa send failed: %s", e)
                return None
            self.seq = seq
            if ptype == proto.T_TELEM:
                now = time.monotonic()
                self.sent_telem[seq] = now
                for k in [k for k, ts in self.sent_telem.items() if now - ts > self.cfg.telem_max_age_s * 2]:
                    del self.sent_telem[k]
            return seq

    def _read(self, rel: str) -> str | None:
        try:
            return (self.sysfs / rel).read_text().strip()
        except OSError:
            return None

    def local_status(self) -> dict:
        op = self._read(f"sys/class/net/{self.cfg.lte_if}/operstate")
        carrier = self._read(f"sys/class/net/{self.cfg.lte_if}/carrier")
        lte = 1 if op is None else (2 if op == "up" or (op == "unknown" and carrier == "1") else 1)
        ts = self._read(f"sys/class/net/{self.cfg.tailscale_if}/operstate")
        t = self._read("sys/class/thermal/thermal_zone0/temp")
        try:
            temp = int(t) / 1000 if t else None
        except ValueError:
            temp = None
        return {"lte": lte, "tailscale_up": ts in ("up", "unknown"), "pi_temp_c": temp}

    def send_telem(self, reply_to: int = 0) -> int | None:
        t = telem_mod.build(self.v.snapshot(), commands_enabled=self.cfg.commands_enabled, reply_to=reply_to,
                            **self.local_status())
        t.alt_min_m, t.alt_max_m = self.limits.min_alt_m, self.limits.max_alt_m
        self._last_armed = t.armed
        return self._send(proto.T_TELEM, proto.encode_telem(t))

    def send_result(self, r: proto.CmdResult) -> None:
        self._send(proto.T_CMD_RESULT, proto.encode_result(r), want_ack=True)

    def on_vehicle_text(self, item: dict) -> None:
        sev = item.get("severity")
        if isinstance(sev, int) and sev <= 4:
            try:
                self._texts.put_nowait((sev, str(item.get("text", ""))))
            except queue.Full:
                pass

    # -- incoming ---------------------------------------------------------
    def on_packet(self, p: mt.RxPacket) -> None:
        if not proto.is_ours(p.payload):
            return
        if self.cfg.peer is not None and p.from_node != self.cfg.peer:
            log.info("ignored X500 packet from unexpected radio %s", mt.node_str(p.from_node))
            return
        self.stats["rx"] += 1
        try:
            pkt = proto.unpack(self.key, p.payload)
        except proto.BadTag:
            self.stats["bad_tag"] += 1
            log.warning("rejected packet with a bad authentication tag from %s", mt.node_str(p.from_node))
            return
        except proto.ProtoError as e:
            log.warning("rejected packet: %s", e)
            return
        if pkt.ptype not in proto.FROM_GCS:
            return
        if not self.counter.accept(pkt.seq):
            self.stats["replay"] += 1
            log.warning("rejected replayed/old %s counter=%d (last accepted %d)", pkt.type_name, pkt.seq,
                        self.counter.value)
            return
        if pkt.ptype == proto.T_STATUS_REQ:
            self.stats["status_req"] += 1
            now = time.monotonic()
            if now - self._last_status >= self.cfg.status_min_gap_s:
                self._last_status = now
                self.send_telem(reply_to=pkt.seq)
            return
        self._on_command(pkt)

    def _on_command(self, pkt: proto.Packet) -> None:
        try:
            c = proto.decode_command(pkt.body)
        except proto.ProtoError as e:
            self.send_result(proto.CmdResult(pkt.seq, 0, proto.R_BAD_ARG, None, str(e)))
            return
        self.stats["commands"] += 1
        log.info("command %s arg=%d counter=%d", c.name, c.arg, pkt.seq)
        if not self.cfg.commands_enabled:
            self.send_result(proto.CmdResult(pkt.seq, c.cmd, proto.R_DISABLED, None,
                                             "commands are disabled on the Pi (MESH_COMMANDS=0)"))
            return
        with self._tx_lock:
            sent = self.sent_telem.get(c.ref_seq) if c.ref_sid == self.sid else None
        if sent is None or time.monotonic() - sent > self.cfg.telem_max_age_s:
            self.send_result(proto.CmdResult(pkt.seq, c.cmd, proto.R_STALE, None,
                                             "the command refers to telemetry that is too old or from before a "
                                             "restart of x500-mesh - request status and try again"))
            return
        if c.cmd not in proto.COMMANDS:
            self.send_result(proto.CmdResult(pkt.seq, c.cmd, proto.R_BAD_ARG, None, "unknown command"))
            return
        # One command at a time, never queued behind another: a command that waited could run
        # in a vehicle state the operator no longer sees. The operator re-sends if still needed.
        if self._busy.is_set():
            self.send_result(proto.CmdResult(pkt.seq, c.cmd, proto.R_BUSY, None,
                                             "another command is still running - try again"))
            return
        self._busy.set()
        self._cmds.put_nowait((c, pkt.seq))
        self.send_result(proto.CmdResult(pkt.seq, c.cmd, proto.R_RECEIVED, None, "executing"))

    # -- loops -------------------------------------------------------------
    def command_loop(self) -> None:
        while not self._stop.is_set():
            try:
                c, counter = self._cmds.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                res = self.executor.execute(c, counter)
            finally:
                self._busy.clear()
            log.info("command %s -> %s %s", c.name, res.result_name, res.text)
            self.send_result(res)
            self.send_telem()

    def run(self, radio: mt.MeshRadio) -> None:
        self.radio = radio
        threading.Thread(target=self.command_loop, name="mesh-commands", daemon=True).start()
        last = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            interval = self.cfg.idle_interval_s if self._last_armed is False else self.cfg.interval_s
            if radio.ready and now - last >= interval:
                last = now
                self.send_telem()
            if radio.ready and now - self._last_text >= self.cfg.text_min_gap_s:
                try:
                    sev, text = self._texts.get_nowait()
                    self._last_text = now
                    self._send(proto.T_TEXT, proto.encode_text(sev, text))
                except queue.Empty:
                    pass
            self._stop.wait(0.2)

    def stop(self) -> None:
        self._stop.set()


# ---------------------------------------------------------------------------- setup helpers
def read_key(path: str) -> bytes:
    st = os.stat(path)
    if st.st_mode & 0o077:
        raise PermissionError(f"{path} must not be readable by group/others (chmod 600)")
    with open(path, encoding="ascii") as f:
        return proto.parse_key(f.read())


def write_key(path: str, text: str) -> str:
    key = proto.parse_key(text)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key.hex() + "\n")
    os.chmod(path + ".tmp", 0o600)
    os.replace(path + ".tmp", path)
    return proto.key_fingerprint(key)


def check_port(port: str, fc_glob: str, byid_dir: str = "/dev/serial/by-id") -> None:
    """Refuse a MESH_PORT that is (or resolves to) the flight controller's serial device."""
    if not port:
        raise ValueError("MESH_PORT is not set (use the /dev/serial/by-id/... path of the T-Echo)")
    real = os.path.realpath(port)
    if fc_glob:
        import fnmatch

        if fnmatch.fnmatch(os.path.basename(port), fc_glob):
            raise ValueError(f"MESH_PORT {port} matches FC_BYID_GLOB - that is the flight controller")
        for p in glob.glob(os.path.join(byid_dir, fc_glob)):
            if os.path.realpath(p) == real:
                raise ValueError(f"MESH_PORT {port} is the flight controller ({p}) - refusing to open it")


def config_from(conf: dict) -> tuple[MeshConfig, Limits]:
    def f(k, d):
        try:
            return float(conf.get(k) or d)
        except ValueError:
            return d
    dest = mt.parse_node_id(conf.get("MESH_DEST") or "") or mt.BROADCAST
    limits = Limits(min_alt_m=f("MESH_MIN_ALT", 2.0), max_alt_m=f("MESH_MAX_ALT", 30.0))
    if not 0 < limits.min_alt_m <= limits.max_alt_m <= 120:
        raise ValueError("MESH_MIN_ALT/MESH_MAX_ALT must satisfy 0 < min <= max <= 120")
    cfg = MeshConfig(channel=int(f("MESH_CHANNEL", 0)), dest=dest,
                     peer=mt.parse_node_id(conf.get("MESH_PEER") or ""),
                     interval_s=max(3.0, f("MESH_INTERVAL", 10.0)),
                     idle_interval_s=max(3.0, f("MESH_INTERVAL_IDLE", 30.0)),
                     commands_enabled=(conf.get("MESH_COMMANDS") or "0").strip() == "1",
                     telem_max_age_s=max(10.0, f("MESH_CMD_MAX_TELEM_AGE", 60.0)),
                     lte_if=conf.get("LTE_IF") or "eth1", tailscale_if=conf.get("TAILSCALE_IF") or "tailscale0")
    return cfg, limits


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="x500-mesh", description=__doc__.split("\n\n")[0])
    ap.add_argument("--check", action="store_true", help="validate the configuration and exit")
    ap.add_argument("--set-key", action="store_true",
                    help="read the 64-hex-character key (shown by the desktop app) from stdin into MESH_KEY_FILE")
    ap.add_argument("--list-ports", action="store_true", help="list /dev/serial/by-id entries")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stdout)
    conf = conf_mod.load()
    key_file = conf.get("MESH_KEY_FILE") or "/etc/x500/mesh.key"

    if args.list_ports:
        for p in sorted(glob.glob("/dev/serial/by-id/*")):
            print(f"{p} -> {os.path.realpath(p)}")
        return 0
    if args.set_key:
        fp = write_key(key_file, sys.stdin.read())
        print(f"key written to {key_file} (mode 600), fingerprint {fp} - compare with the desktop app")
        return 0
    try:
        cfg, limits = config_from(conf)
        port = conf.get("MESH_PORT") or ""
        check_port(port, conf.get("FC_BYID_GLOB") or "")
        key = read_key(key_file)
    except (ValueError, OSError) as e:
        print(f"x500-mesh: configuration error: {e}", file=sys.stderr)
        return 2
    summary = (f"port={port} channel={cfg.channel} dest={mt.node_str(cfg.dest)} peer={mt.node_str(cfg.peer)} "
               f"interval={cfg.interval_s:g}s/idle {cfg.idle_interval_s:g}s commands={'ENABLED' if cfg.commands_enabled else 'disabled'} "
               f"alt={limits.min_alt_m:g}..{limits.max_alt_m:g}m key={proto.key_fingerprint(key)}")
    if args.check:
        print("OK " + summary)
        return 0

    from ..transport.streams import TcpStream
    from .preflight import parse_endpoint

    host, mport = parse_endpoint(conf["MAVLINK_ENDPOINT"])
    svc_holder: dict = {}
    vehicle = VehicleLink(lambda: TcpStream(host, mport), sysid=int(conf["MAVLINK_SYSID"]),
                          compid=int(conf.get("MESH_COMPID") or 27), target_sysid=int(conf["TARGET_SYSID"] or 0),
                          limits=limits, on_text=lambda item: svc_holder["svc"].on_vehicle_text(item))
    state_dir = Path(conf.get("MESH_STATE_DIR") or "/var/lib/x500-mesh")
    svc = MeshPiService(key, cfg, vehicle, CommandExecutor(vehicle, limits), CounterFile(state_dir / "counter"),
                        session_file=state_dir / "session", limits=limits)
    svc_holder["svc"] = svc

    def on_status(st: dict) -> None:
        log.info("radio %s node=%s fw=%s %s", st["state"], st["my_node_str"], st["firmware"], st["error"] or "")

    radio = mt.MeshRadio(lambda: mt.open_serial(port), on_packet=svc.on_packet, on_status=on_status)
    signal.signal(signal.SIGTERM, lambda *_: svc.stop())
    signal.signal(signal.SIGINT, lambda *_: svc.stop())
    log.info("x500-mesh starting: %s", summary)
    vehicle.start()
    radio.start()
    try:
        svc.run(radio)
    finally:
        radio.stop()
        vehicle.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
