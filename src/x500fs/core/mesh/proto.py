"""X500 mesh application protocol (payload of a Meshtastic PRIVATE_APP packet).

Every packet, in both directions, is authenticated with HMAC-SHA256 over a
32-byte key shared by the laptop (Windows Credential Manager) and the Pi
(``/etc/x500/mesh.key``, root-only). The Meshtastic channel PSK encrypts the
radio traffic as well, but it is shared by every radio on the channel and has
no replay protection, so this layer does not rely on it.

Layout (little-endian)::

    magic "X5" | ver u8 | type u8 | sid u32 | seq u32 | body ... | tag[16]

* ``sid`` - random per sender process start (lets the receiver detect restarts).
* ``seq`` - strictly increasing per sender. For laptop -> Pi packets it is the
  anti-replay counter: the Pi persists the highest value it accepted and
  rejects anything not greater.
* A COMMAND carries the (sid, seq) of the Pi telemetry the operator was looking
  at. The Pi rejects it if that telemetry is not its own current session or was
  sent too long ago, which bounds how stale a delayed/withheld command can be
  without needing synchronised clocks.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import struct
from dataclasses import asdict, dataclass, field
from typing import Any

MAGIC = b"X5"
VERSION = 1
TAG_LEN = 16
KEY_LEN = 32
MAX_PAYLOAD = 220          # Meshtastic DATA_PAYLOAD_LEN is 233; keep a margin
_DOMAIN = b"x500mesh/1"
_HDR = struct.Struct("<2sBBII")

# packet types
T_TELEM = 1        # Pi -> laptop
T_TEXT = 2         # Pi -> laptop (vehicle STATUSTEXT, warnings and worse)
T_STATUS_REQ = 3   # laptop -> Pi
T_COMMAND = 4      # laptop -> Pi
T_CMD_RESULT = 5   # Pi -> laptop

TYPE_NAMES = {T_TELEM: "TELEM", T_TEXT: "TEXT", T_STATUS_REQ: "STATUS_REQ", T_COMMAND: "COMMAND",
              T_CMD_RESULT: "CMD_RESULT"}
FROM_PI = frozenset({T_TELEM, T_TEXT, T_CMD_RESULT})
FROM_GCS = frozenset({T_STATUS_REQ, T_COMMAND})

# commands (closed list; the Pi refuses anything else)
CMD_RTL = 1
CMD_LAND = 2
CMD_BRAKE = 3
CMD_LOITER = 4
CMD_DISARM = 5        # only while the vehicle reports it is on the ground; never forced
CMD_ARM_TAKEOFF = 6   # GUIDED -> arm (not forced) -> NAV_TAKEOFF to arg (cm, relative)
CMD_SET_ALT = 7       # in the air: GUIDED, hold current lat/lon, go to arg (cm, relative)

COMMANDS = {
    CMD_RTL: "RTL", CMD_LAND: "LAND", CMD_BRAKE: "BRAKE", CMD_LOITER: "LOITER", CMD_DISARM: "DISARM",
    CMD_ARM_TAKEOFF: "ARM_TAKEOFF", CMD_SET_ALT: "SET_ALT",
}
COMMANDS_WITH_ALT = frozenset({CMD_ARM_TAKEOFF, CMD_SET_ALT})

# command result codes
R_RECEIVED = 0       # authenticated and accepted for execution (interim)
R_OK = 1
R_PRECONDITION = 2   # refused by the Pi: vehicle state does not allow it
R_FC_REJECTED = 3    # the flight controller answered with a non-ACCEPTED COMMAND_ACK
R_NO_ACK = 4
R_DISABLED = 5       # commands are disabled on the Pi (MESH_COMMANDS=0)
R_BAD_ARG = 6
R_STALE = 7          # the telemetry the operator saw is too old / from another Pi session
R_BUSY = 8
R_INTERNAL = 9
R_SIMULATED = 10

RESULT_NAMES = {
    R_RECEIVED: "RECEIVED", R_OK: "OK", R_PRECONDITION: "PRECONDITION", R_FC_REJECTED: "FC_REJECTED",
    R_NO_ACK: "NO_ACK", R_DISABLED: "DISABLED", R_BAD_ARG: "BAD_ARG", R_STALE: "STALE", R_BUSY: "BUSY",
    R_INTERNAL: "INTERNAL", R_SIMULATED: "SIMULATED",
}
FINAL_RESULTS = frozenset(RESULT_NAMES) - {R_RECEIVED}

# telemetry flags
F_VEHICLE_LINK = 1 << 0   # fresh vehicle HEARTBEAT on the Pi
F_ARMED = 1 << 1
F_POS_VALID = 1 << 2
F_TAILSCALE_UP = 1 << 3
F_COMMANDS_ENABLED = 1 << 4

LANDED_NAMES = {0: "UNDEFINED", 1: "ON_GROUND", 2: "IN_AIR", 3: "TAKEOFF", 4: "LANDING"}
LTE_NAMES = {0: "unknown", 1: "down", 2: "up"}


class ProtoError(ValueError):
    pass


class BadTag(ProtoError):
    pass


# ---------------------------------------------------------------------------- keys
def new_key() -> bytes:
    return os.urandom(KEY_LEN)


def parse_key(text: str) -> bytes:
    """A key as 64 hex characters (whitespace and ':' ignored)."""
    clean = "".join(ch for ch in (text or "") if ch not in " \t\r\n:")
    try:
        key = bytes.fromhex(clean)
    except ValueError:
        raise ProtoError("key must be hexadecimal") from None
    if len(key) != KEY_LEN:
        raise ProtoError(f"key must be {KEY_LEN} bytes ({KEY_LEN * 2} hex characters), got {len(key)}")
    if key == bytes(KEY_LEN):
        raise ProtoError("all-zero key refused")
    return key


def key_fingerprint(key: bytes) -> str:
    """Short, non-secret identifier to compare the laptop and Pi keys."""
    return hashlib.sha256(b"x500mesh-fp" + key).hexdigest()[:12]


def new_session_id() -> int:
    return int.from_bytes(os.urandom(4), "little") or 1


# ---------------------------------------------------------------------------- framing
def _tag(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, _DOMAIN + data, hashlib.sha256).digest()[:TAG_LEN]


def pack(key: bytes, ptype: int, sid: int, seq: int, body: bytes) -> bytes:
    if ptype not in TYPE_NAMES:
        raise ProtoError(f"unknown packet type {ptype}")
    data = _HDR.pack(MAGIC, VERSION, ptype, sid & 0xFFFFFFFF, seq & 0xFFFFFFFF) + body
    out = data + _tag(key, data)
    if len(out) > MAX_PAYLOAD:
        raise ProtoError(f"packet too large ({len(out)} > {MAX_PAYLOAD})")
    return out


@dataclass(frozen=True)
class Packet:
    ptype: int
    sid: int
    seq: int
    body: bytes

    @property
    def type_name(self) -> str:
        return TYPE_NAMES.get(self.ptype, str(self.ptype))


def is_ours(payload: bytes) -> bool:
    return len(payload) >= _HDR.size + TAG_LEN and payload[:2] == MAGIC


def unpack(key: bytes, payload: bytes) -> Packet:
    """Verify and split a packet. Raises BadTag/ProtoError; never returns unauthenticated data."""
    if not is_ours(payload):
        raise ProtoError("not an X500 mesh packet")
    data, tag = payload[:-TAG_LEN], payload[-TAG_LEN:]
    if not hmac.compare_digest(tag, _tag(key, data)):
        raise BadTag("authentication failed (wrong key or corrupted packet)")
    magic, ver, ptype, sid, seq = _HDR.unpack_from(data)
    if ver != VERSION:
        raise ProtoError(f"unsupported protocol version {ver}")
    if ptype not in TYPE_NAMES:
        raise ProtoError(f"unknown packet type {ptype}")
    return Packet(ptype, sid, seq, bytes(data[_HDR.size:]))


# ---------------------------------------------------------------------------- telemetry
_TELEM = struct.Struct("<HBBHiihHHhHbhBBHBhBHIBB")
_U16_NA = 0xFFFF
_I16_NA = -0x8000
_U8_NA = 0xFF


@dataclass
class Telem:
    vehicle_link: bool = False
    armed: bool | None = None
    custom_mode: int | None = None
    system_status: int | None = None
    hb_age_s: float | None = None          # age of the vehicle HEARTBEAT on the Pi when sent
    lat: float | None = None               # degrees
    lon: float | None = None
    rel_alt_m: float | None = None
    groundspeed_ms: float | None = None
    heading_deg: float | None = None
    climb_ms: float | None = None
    batt_v: float | None = None
    batt_pct: int | None = None
    batt_a: float | None = None
    gps_fix: int | None = None
    satellites: int | None = None
    ekf_flags: int | None = None
    landed_state: int | None = None
    pi_temp_c: float | None = None
    lte: int = 0                           # 0 unknown, 1 down, 2 up
    tailscale_up: bool = False
    gcs_age_s: int | None = None           # seconds since a GCS HEARTBEAT was last seen on the router
    commands_enabled: bool = False
    reply_to: int = 0                      # STATUS_REQ counter this answers, 0 = periodic
    alt_min_m: float | None = None         # the Pi's MESH_MIN_ALT / MESH_MAX_ALT (commands outside are refused)
    alt_max_m: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _clamp(v: float, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(round(v))))


def _opt(v, scale, lo, hi, na):
    return na if v is None else _clamp(float(v) * scale, lo, hi - (1 if na == hi else 0))


def encode_telem(t: Telem) -> bytes:
    flags = ((F_VEHICLE_LINK if t.vehicle_link else 0) | (F_ARMED if t.armed else 0)
             | (F_POS_VALID if t.lat is not None and t.lon is not None else 0)
             | (F_TAILSCALE_UP if t.tailscale_up else 0) | (F_COMMANDS_ENABLED if t.commands_enabled else 0))
    pos = t.lat is not None and t.lon is not None
    return _TELEM.pack(
        flags,
        _U8_NA if t.custom_mode is None else _clamp(t.custom_mode, 0, 254),
        _U8_NA if t.system_status is None else _clamp(t.system_status, 0, 254),
        _opt(t.hb_age_s, 10, 0, _U16_NA, _U16_NA),
        _clamp(t.lat * 1e7, -900000000, 900000000) if pos else 0,
        _clamp(t.lon * 1e7, -1800000000, 1800000000) if pos else 0,
        _opt(t.rel_alt_m, 10, -0x7FFF, 0x7FFF, _I16_NA),
        _opt(t.groundspeed_ms, 100, 0, _U16_NA, _U16_NA),
        _opt(None if t.heading_deg is None else t.heading_deg % 360, 100, 0, 35999, _U16_NA),
        _opt(t.climb_ms, 100, -0x7FFF, 0x7FFF, _I16_NA),
        _opt(t.batt_v, 1000, 0, _U16_NA, _U16_NA),
        -1 if t.batt_pct is None else _clamp(t.batt_pct, 0, 100),
        _opt(t.batt_a, 100, -0x7FFF, 0x7FFF, _I16_NA),
        _U8_NA if t.gps_fix is None else _clamp(t.gps_fix, 0, 254),
        _U8_NA if t.satellites is None else _clamp(t.satellites, 0, 254),
        _U16_NA if t.ekf_flags is None else _clamp(t.ekf_flags, 0, 0xFFFE),
        0 if t.landed_state is None else _clamp(t.landed_state, 0, 254),
        _opt(t.pi_temp_c, 10, -0x7FFF, 0x7FFF, _I16_NA),
        t.lte if t.lte in LTE_NAMES else 0,
        _opt(t.gcs_age_s, 1, 0, _U16_NA, _U16_NA),
        t.reply_to & 0xFFFFFFFF,
        0 if t.alt_min_m is None else _clamp(t.alt_min_m, 1, 255),
        0 if t.alt_max_m is None else _clamp(t.alt_max_m, 1, 255),
    )


def decode_telem(body: bytes) -> Telem:
    if len(body) != _TELEM.size:
        raise ProtoError(f"TELEM body must be {_TELEM.size} bytes, got {len(body)}")
    (flags, mode, sstat, hb_age, lat, lon, alt, gs, hdg, climb, bmv, bpct, bca, fix, sats, ekf, landed,
     temp, lte, gcs_age, reply, amin, amax) = _TELEM.unpack(body)
    pos = bool(flags & F_POS_VALID)
    return Telem(
        vehicle_link=bool(flags & F_VEHICLE_LINK),
        armed=bool(flags & F_ARMED) if flags & F_VEHICLE_LINK else None,
        custom_mode=None if mode == _U8_NA else mode,
        system_status=None if sstat == _U8_NA else sstat,
        hb_age_s=None if hb_age == _U16_NA else hb_age / 10,
        lat=lat / 1e7 if pos else None,
        lon=lon / 1e7 if pos else None,
        rel_alt_m=None if alt == _I16_NA else alt / 10,
        groundspeed_ms=None if gs == _U16_NA else gs / 100,
        heading_deg=None if hdg == _U16_NA else hdg / 100,
        climb_ms=None if climb == _I16_NA else climb / 100,
        batt_v=None if bmv == _U16_NA else bmv / 1000,
        batt_pct=None if bpct < 0 else bpct,
        batt_a=None if bca == _I16_NA else bca / 100,
        gps_fix=None if fix == _U8_NA else fix,
        satellites=None if sats == _U8_NA else sats,
        ekf_flags=None if ekf == _U16_NA else ekf,
        landed_state=landed or None,
        pi_temp_c=None if temp == _I16_NA else temp / 10,
        lte=lte if lte in LTE_NAMES else 0,
        tailscale_up=bool(flags & F_TAILSCALE_UP),
        gcs_age_s=None if gcs_age == _U16_NA else gcs_age,
        commands_enabled=bool(flags & F_COMMANDS_ENABLED),
        reply_to=reply,
        alt_min_m=amin or None,
        alt_max_m=amax or None,
    )


# ---------------------------------------------------------------------------- text
MAX_TEXT_BYTES = 120


def encode_text(severity: int, text: str) -> bytes:
    raw = (text or "").encode("utf-8")[:MAX_TEXT_BYTES]
    return bytes([_clamp(severity, 0, 7)]) + raw.decode("utf-8", "ignore").encode("utf-8")


def decode_text(body: bytes) -> tuple[int, str]:
    if not body:
        raise ProtoError("empty TEXT")
    return body[0], body[1:].decode("utf-8", "replace")


# ---------------------------------------------------------------------------- commands
_CMD = struct.Struct("<BiII")
_RES = struct.Struct("<IBBBB")


@dataclass(frozen=True)
class Command:
    cmd: int
    arg: int = 0            # altitude in cm (relative to home) for ARM_TAKEOFF / SET_ALT
    ref_sid: int = 0        # Pi telemetry the operator saw
    ref_seq: int = 0

    @property
    def name(self) -> str:
        return COMMANDS.get(self.cmd, f"#{self.cmd}")


def encode_command(c: Command) -> bytes:
    if c.cmd not in COMMANDS:
        raise ProtoError(f"unknown command {c.cmd}")
    return _CMD.pack(c.cmd, int(c.arg), c.ref_sid & 0xFFFFFFFF, c.ref_seq & 0xFFFFFFFF)


def decode_command(body: bytes) -> Command:
    if len(body) != _CMD.size:
        raise ProtoError(f"COMMAND body must be {_CMD.size} bytes, got {len(body)}")
    cmd, arg, sid, seq = _CMD.unpack(body)
    return Command(cmd, arg, sid, seq)


@dataclass(frozen=True)
class CmdResult:
    ref_counter: int          # the COMMAND's seq (laptop counter)
    cmd: int
    result: int
    mav_result: int | None = None   # COMMAND_ACK result from the flight controller, if any
    text: str = ""

    @property
    def result_name(self) -> str:
        return RESULT_NAMES.get(self.result, str(self.result))

    @property
    def final(self) -> bool:
        return self.result in FINAL_RESULTS

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.update(result_name=self.result_name, cmd_name=COMMANDS.get(self.cmd, str(self.cmd)), final=self.final)
        return d


def encode_result(r: CmdResult) -> bytes:
    stage = 1 if r.final else 0
    raw = (r.text or "").encode("utf-8")[:80].decode("utf-8", "ignore").encode("utf-8")
    return _RES.pack(r.ref_counter & 0xFFFFFFFF, r.cmd & 0xFF, r.result & 0xFF,
                     _U8_NA if r.mav_result is None else r.mav_result & 0xFF, stage) + raw


def decode_result(body: bytes) -> CmdResult:
    if len(body) < _RES.size:
        raise ProtoError("CMD_RESULT too short")
    ref, cmd, res, mav, _stage = _RES.unpack_from(body)
    return CmdResult(ref, cmd, res, None if mav == _U8_NA else mav, body[_RES.size:].decode("utf-8", "replace"))


@dataclass
class Counter:
    """Laptop-side monotonic counter: never below wall-clock seconds, so a reinstall
    (lost state) still produces values above what the Pi last accepted."""

    last: int = 0
    _now: Any = field(default=None, repr=False)

    def next(self) -> int:
        import time
        now = int((self._now or time.time)())
        self.last = max(self.last + 1, now)
        return self.last
