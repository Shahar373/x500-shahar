"""Minimal Meshtastic serial-API client (stdlib only, no ``meshtastic`` package).

A Meshtastic radio on USB (here: LilyGO T-Echo) speaks a framed protobuf
stream: ``0x94 0xC3 <len hi> <len lo> <protobuf>``; bytes outside frames are
the firmware's debug log. Only the handful of fields this link needs are
encoded/decoded here (field numbers from meshtastic/protobufs ``mesh.proto``):

* ToRadio: packet=1, want_config_id=3, heartbeat=7
* FromRadio: packet=2, my_info=3, config_complete_id=7, rebooted=8,
  queueStatus=11, metadata=13
* MeshPacket: from=1, to=2, channel=3, decoded=4, id=6, rx_snr=8,
  hop_limit=9, want_ack=10, rx_rssi=12, hop_start=15
* Data: portnum=1, payload=2, request_id=6; Routing.error_reason=3

The X500 traffic uses ``PRIVATE_APP`` (256). This module never sends
anything to the flight controller; it only moves bytes to/from the radio.
"""

from __future__ import annotations

import logging
import os
import random
import struct
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable

log = logging.getLogger(__name__)

START1, START2 = 0x94, 0xC3
MAX_FRAME = 512
BROADCAST = 0xFFFFFFFF
PORT_TEXT = 1
PORT_ROUTING = 5
PORT_ADMIN = 6
PORT_PRIVATE = 256

ROUTING_ERRORS = {
    0: "NONE", 1: "NO_ROUTE", 2: "GOT_NAK", 3: "TIMEOUT", 4: "NO_INTERFACE", 5: "MAX_RETRANSMIT",
    6: "NO_CHANNEL", 7: "TOO_LARGE", 8: "NO_RESPONSE", 9: "DUTY_CYCLE_LIMIT", 32: "BAD_REQUEST",
    33: "NOT_AUTHORIZED", 34: "PKI_FAILED", 35: "PKI_UNKNOWN_PUBKEY", 36: "ADMIN_BAD_SESSION_KEY",
    37: "ADMIN_PUBLIC_KEY_UNAUTHORIZED", 38: "RATE_LIMIT_EXCEEDED", 39: "PKI_SEND_FAIL_PUBLIC_KEY",
}


# ---------------------------------------------------------------------------- node ids
def parse_node_id(text: str | int | None) -> int | None:
    """'!a1b2c3d4', 'a1b2c3d4', '0xa1b2c3d4' or a decimal number -> int; '' -> None."""
    if text is None:
        return None
    if isinstance(text, int):
        return text & 0xFFFFFFFF or None
    t = text.strip().lower()
    if not t:
        return None
    try:
        if t.startswith("!"):
            v = int(t[1:], 16)
        elif t.startswith("0x"):
            v = int(t, 16)
        elif t.isdigit():
            v = int(t)
        else:
            v = int(t, 16)
    except ValueError:
        raise ValueError(f"invalid Meshtastic node id {text!r} (expected e.g. !a1b2c3d4)") from None
    if not 0 < v < BROADCAST:
        raise ValueError(f"invalid Meshtastic node id {text!r}")
    return v


def node_str(n: int | None) -> str:
    return "—" if n is None else f"!{n & 0xFFFFFFFF:08x}"


# ---------------------------------------------------------------------------- protobuf
def _varint(v: int) -> bytes:
    v &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _key(field_no: int, wt: int) -> bytes:
    return _varint((field_no << 3) | wt)


def f_varint(n: int, v: int) -> bytes:
    return _key(n, 0) + _varint(int(v))


def f_fixed32(n: int, v: int) -> bytes:
    return _key(n, 5) + struct.pack("<I", v & 0xFFFFFFFF)


def f_bytes(n: int, b: bytes) -> bytes:
    return _key(n, 2) + _varint(len(b)) + b


def _read_varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = result = 0
    while True:
        if i >= len(buf):
            raise ValueError("truncated varint")
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, i
        shift += 7
        if shift > 63:
            raise ValueError("varint too long")


def parse_fields(buf: bytes) -> dict[int, list]:
    """Protobuf message -> {field: [values]}. varint -> int, fixed -> bytes, len -> bytes."""
    out: dict[int, list] = {}
    i = 0
    while i < len(buf):
        key, i = _read_varint(buf, i)
        fn, wt = key >> 3, key & 7
        if wt == 0:
            v, i = _read_varint(buf, i)
        elif wt == 1:
            v, i = bytes(buf[i:i + 8]), i + 8
        elif wt == 2:
            ln, i = _read_varint(buf, i)
            v, i = bytes(buf[i:i + ln]), i + ln
        elif wt == 5:
            v, i = bytes(buf[i:i + 4]), i + 4
        else:
            raise ValueError(f"unsupported wire type {wt}")
        if i > len(buf):
            raise ValueError("truncated field")
        out.setdefault(fn, []).append(v)
    return out


def _first(f: dict, n: int, default=None):
    v = f.get(n)
    return v[-1] if v else default


def _u32(b) -> int | None:
    return struct.unpack("<I", b)[0] if isinstance(b, bytes) and len(b) == 4 else None


def _f32(b) -> float | None:
    return struct.unpack("<f", b)[0] if isinstance(b, bytes) and len(b) == 4 else None


def _i32(v) -> int | None:
    if not isinstance(v, int):
        return None
    v &= 0xFFFFFFFF
    return v - (1 << 32) if v & 0x80000000 else v


def encode_packet(payload: bytes, *, to: int = BROADCAST, channel: int = 0, portnum: int = PORT_PRIVATE,
                  packet_id: int = 0, want_ack: bool = False, hop_limit: int = 3, want_response: bool = False,
                  pki_encrypted: bool = False) -> bytes:
    data = f_varint(1, portnum) + f_bytes(2, payload) + (f_varint(3, 1) if want_response else b"")
    mp = f_fixed32(2, to) + (f_varint(3, channel) if channel else b"") + f_bytes(4, data)
    if packet_id:
        mp += f_fixed32(6, packet_id)
    if hop_limit:
        mp += f_varint(9, hop_limit)
    if want_ack:
        mp += f_varint(10, 1)
    if pki_encrypted:
        mp += f_varint(17, 1)
    return f_bytes(1, mp)          # ToRadio.packet


# AdminMessage (admin.proto). Only what the shutdown buttons need.
ADMIN_SESSIONKEY_CONFIG = 8


def encode_admin_session_key_request() -> bytes:
    """AdminMessage.get_config_request = SESSIONKEY_CONFIG: any admin reply carries session_passkey."""
    return f_varint(5, ADMIN_SESSIONKEY_CONFIG)


def encode_admin_shutdown(seconds: int, passkey: bytes | None) -> bytes:
    return f_varint(98, seconds) + (f_bytes(101, passkey) if passkey else b"")


def decode_admin_passkey(payload: bytes) -> bytes | None:
    try:
        v = _first(parse_fields(payload), 101)
    except ValueError:
        return None
    return v if isinstance(v, bytes) and v else None


def encode_want_config(config_id: int) -> bytes:
    return f_varint(3, config_id)


def encode_heartbeat() -> bytes:
    return f_bytes(7, b"")         # ToRadio.heartbeat (keeps the serial API session alive)


def frame(toradio: bytes) -> bytes:
    if len(toradio) > MAX_FRAME:
        raise ValueError("frame too large")
    return bytes([START1, START2, len(toradio) >> 8, len(toradio) & 0xFF]) + toradio


@dataclass
class RxPacket:
    from_node: int | None
    to_node: int | None
    channel: int
    portnum: int | None
    payload: bytes
    packet_id: int | None
    request_id: int | None
    rx_snr: float | None
    rx_rssi: int | None
    hop_limit: int | None
    hop_start: int | None
    encrypted: bool = False

    @property
    def hops(self) -> int | None:
        if self.hop_start is None or self.hop_limit is None or self.hop_start < self.hop_limit:
            return None
        return self.hop_start - self.hop_limit


def decode_packet(mp: bytes) -> RxPacket:
    f = parse_fields(mp)
    dec = _first(f, 4)
    d = parse_fields(dec) if isinstance(dec, bytes) else {}
    snr = _f32(_first(f, 8))
    return RxPacket(
        from_node=_u32(_first(f, 1)),
        to_node=_u32(_first(f, 2)),
        channel=_first(f, 3, 0) or 0,
        portnum=_first(d, 1),
        payload=_first(d, 2, b"") or b"",
        packet_id=_u32(_first(f, 6)),
        request_id=_u32(_first(d, 6)),
        rx_snr=None if snr is None else round(snr, 2),
        rx_rssi=_i32(_first(f, 12)),
        hop_limit=_first(f, 9),
        hop_start=_first(f, 15),
        encrypted=5 in f and not dec,
    )


def decode_fromradio(buf: bytes) -> tuple[str, object]:
    f = parse_fields(buf)
    if 2 in f:
        return "packet", decode_packet(f[2][-1])
    if 3 in f:
        mi = parse_fields(f[3][-1])
        return "my_info", _first(mi, 1)
    if 7 in f:
        return "config_complete", _first(f, 7)
    if 8 in f:
        return "rebooted", True
    if 13 in f:
        md = parse_fields(f[13][-1])
        fw = _first(md, 1, b"")
        return "metadata", fw.decode("utf-8", "replace") if isinstance(fw, bytes) else ""
    if 11 in f:
        qs = parse_fields(f[11][-1])
        return "queue_status", {"res": _i32(_first(qs, 1, 0)), "free": _first(qs, 2), "maxlen": _first(qs, 3),
                                "packet_id": _first(qs, 4)}
    return "other", None


def decode_routing_error(payload: bytes) -> int | None:
    try:
        return _first(parse_fields(payload), 3, 0)
    except ValueError:
        return None


class Deframer:
    """Split the serial byte stream into protobuf frames and debug-log text."""

    def __init__(self):
        self._buf = bytearray()
        self._log = bytearray()
        self.log_lines: deque[str] = deque(maxlen=20)

    def feed(self, data: bytes) -> list[bytes]:
        self._buf += data
        frames = []
        while True:
            i = self._buf.find(bytes([START1]))
            if i < 0:
                self._text(bytes(self._buf))
                self._buf.clear()
                return frames
            if i:
                self._text(bytes(self._buf[:i]))
                del self._buf[:i]
            if len(self._buf) < 4:
                return frames
            if self._buf[1] != START2:
                self._text(bytes(self._buf[:1]))
                del self._buf[:1]
                continue
            ln = (self._buf[2] << 8) | self._buf[3]
            if ln > MAX_FRAME:
                del self._buf[:1]
                continue
            if len(self._buf) < 4 + ln:
                return frames
            frames.append(bytes(self._buf[4:4 + ln]))
            del self._buf[:4 + ln]

    def _text(self, b: bytes) -> None:
        self._log += b
        while b"\n" in self._log:
            line, _, rest = bytes(self._log).partition(b"\n")
            self._log = bytearray(rest)
            s = line.decode("utf-8", "replace").strip()
            if s:
                self.log_lines.append(s[:200])
        if len(self._log) > 400:
            self._log.clear()


# ---------------------------------------------------------------------------- serial
class PosixSerialStream:
    """USB CDC serial port with termios (Linux/Pi): no pyserial needed."""

    def __init__(self, port: str, read_timeout: float = 0.2):
        import termios
        import fcntl

        self.description = f"serial:{port}"
        self._timeout = read_timeout
        self._fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            fcntl.ioctl(self._fd, termios.TIOCEXCL)      # no second opener (e.g. a stray tool)
            attrs = termios.tcgetattr(self._fd)
            attrs[0] = 0                                     # iflag: raw
            attrs[1] = 0                                     # oflag
            attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
            attrs[3] = 0                                     # lflag: no echo, non-canonical
            attrs[4] = attrs[5] = termios.B115200
            attrs[6][termios.VMIN] = 0
            attrs[6][termios.VTIME] = 0
            termios.tcsetattr(self._fd, termios.TCSANOW, attrs)
            termios.tcflush(self._fd, termios.TCIOFLUSH)
        except Exception:
            os.close(self._fd)
            raise

    def recv(self, n: int) -> bytes | None:
        import select

        try:
            r, _, _ = select.select([self._fd], [], [], self._timeout)
            if not r:
                return None
            data = os.read(self._fd, n)
        except OSError as e:
            raise ConnectionError(str(e)) from None
        if not data:
            raise ConnectionError("serial port closed (device unplugged?)")
        return data

    def send(self, data: bytes) -> None:
        import select

        view = memoryview(data)
        deadline = time.monotonic() + 2.0
        try:
            while view:
                select.select([], [self._fd], [], 0.2)
                try:
                    n = os.write(self._fd, view)
                except BlockingIOError:
                    n = 0
                view = view[n:]
                if view and time.monotonic() > deadline:
                    raise ConnectionError("serial write timeout")
        except OSError as e:
            raise ConnectionError(str(e)) from None

    def close(self) -> None:
        try:
            os.close(self._fd)
        except OSError:
            pass


class PySerialStream:
    """Serial port through pyserial (Windows COM ports)."""

    def __init__(self, port: str, read_timeout: float = 0.2):
        import serial  # pyserial

        self.description = f"serial:{port}"
        kw = {"exclusive": True} if sys.platform != "win32" else {}
        self._s = serial.Serial(port, 115200, timeout=read_timeout, write_timeout=2.0, **kw)

    def recv(self, n: int) -> bytes | None:
        try:
            waiting = self._s.in_waiting
            data = self._s.read(max(1, min(n, waiting or 1)))
            if data and self._s.in_waiting:
                data += self._s.read(min(n - len(data), self._s.in_waiting))
        except Exception as e:  # noqa: BLE001 - serial.SerialException etc.
            raise ConnectionError(str(e)) from None
        return data or None

    def send(self, data: bytes) -> None:
        try:
            self._s.write(data)
            self._s.flush()
        except Exception as e:  # noqa: BLE001
            raise ConnectionError(str(e)) from None

    def close(self) -> None:
        try:
            self._s.close()
        except Exception:  # noqa: BLE001
            pass


def open_serial(port: str):
    if not port:
        raise ConnectionError("no serial port configured for the LoRa radio")
    try:
        import serial  # noqa: F401
    except ImportError:
        if os.name == "posix":
            return PosixSerialStream(port)
        raise ConnectionError("pyserial is not installed") from None
    return PySerialStream(port)


def list_ports() -> list[dict]:
    """Serial ports with USB ids (empty when pyserial is unavailable)."""
    try:
        from serial.tools import list_ports as lp
    except ImportError:
        return []
    out = []
    for p in lp.comports():
        out.append({"device": p.device, "description": p.description or "",
                    "vid_pid": f"{p.vid:04x}:{p.pid:04x}" if p.vid is not None and p.pid is not None else "",
                    "serial": p.serial_number or ""})
    return out


# ---------------------------------------------------------------------------- worker
class MeshRadio:
    """One Meshtastic radio on a serial stream: configure, receive, send PRIVATE_APP packets.

    Callbacks run on the worker thread and must not block.
    """

    def __init__(self, stream_factory: Callable[[], object], *,
                 on_packet: Callable[[RxPacket], None],
                 on_status: Callable[[dict], None] | None = None,
                 on_routing: Callable[[int, int], None] | None = None,
                 on_admin: Callable[[RxPacket], None] | None = None,
                 heartbeat_s: float = 60.0, config_timeout_s: float = 15.0,
                 reconnect_min_s: float = 1.0, reconnect_max_s: float = 10.0,
                 hop_limit: int = 3, name: str = "mesh-radio"):
        self.stream_factory = stream_factory
        self.on_packet = on_packet
        self.on_status = on_status
        self.on_routing = on_routing
        self.on_admin = on_admin
        self.heartbeat_s = heartbeat_s
        self.config_timeout_s = config_timeout_s
        self.reconnect_min_s = reconnect_min_s
        self.reconnect_max_s = reconnect_max_s
        self.hop_limit = hop_limit
        self.name = name
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._stream = None
        self._wlock = threading.Lock()
        self._deframer = Deframer()
        self.state = "stopped"
        self.my_node: int | None = None
        self.firmware = ""
        self.error: str | None = None
        self.rx_frames = 0
        self.rx_private = 0
        self.tx_packets = 0
        self.queue_free: int | None = None
        self._config_id = 0

    # ------------------------------------------------------------------
    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name=self.name, daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        s = self._stream
        if s is not None:
            s.close()
        if self._thread:
            self._thread.join(timeout)
        self._set_state("stopped")

    @property
    def ready(self) -> bool:
        return self.state == "ready"

    def status(self) -> dict:
        return {"state": self.state, "my_node": self.my_node, "my_node_str": node_str(self.my_node),
                "firmware": self.firmware, "error": self.error, "rx_frames": self.rx_frames,
                "rx_private": self.rx_private, "tx_packets": self.tx_packets, "queue_free": self.queue_free,
                "port": getattr(self._stream, "description", None), "log": list(self._deframer.log_lines)[-5:]}

    def _set_state(self, state: str, error: str | None = None) -> None:
        self.state = state
        if error is not None or state == "ready":
            self.error = error
        if self.on_status:
            try:
                self.on_status(self.status())
            except Exception:  # noqa: BLE001
                log.exception("mesh status callback failed")

    def send_private(self, payload: bytes, *, to: int = BROADCAST, channel: int = 0,
                     want_ack: bool = False) -> int:
        """Queue one PRIVATE_APP packet on the radio. Returns the Meshtastic packet id."""
        if not self.ready or self._stream is None:
            raise ConnectionError(f"LoRa radio not ready ({self.state})")
        pid = random.randint(1, 0xFFFFFFFE)
        data = frame(encode_packet(payload, to=to, channel=channel, packet_id=pid, want_ack=want_ack,
                                   hop_limit=self.hop_limit))
        self._write(data)
        self.tx_packets += 1
        return pid

    def send_admin(self, admin: bytes, *, to: int, channel: int = 0) -> int:
        """Send one AdminMessage (ADMIN_APP). The firmware PKI-encrypts it to a remote node, which only
        obeys if our public key is in its security.admin_key list. Returns the packet id."""
        if not self.ready or self._stream is None:
            raise ConnectionError(f"LoRa radio not ready ({self.state})")
        pid = random.randint(1, 0xFFFFFFFE)
        self._write(frame(encode_packet(admin, to=to, channel=channel, portnum=PORT_ADMIN, packet_id=pid,
                                        want_ack=True, want_response=True, pki_encrypted=True,
                                        hop_limit=self.hop_limit)))
        self.tx_packets += 1
        return pid

    def _write(self, data: bytes) -> None:
        with self._wlock:
            s = self._stream
            if s is None:
                raise ConnectionError("LoRa radio not connected")
            s.send(data)

    # ------------------------------------------------------------------
    def _run(self) -> None:
        backoff = self.reconnect_min_s
        while not self._stop.is_set():
            self._set_state("connecting")
            try:
                stream = self.stream_factory()
            except Exception as e:  # noqa: BLE001
                self._set_state("failed", f"{type(e).__name__}: {e}")
                self._stop.wait(backoff)
                backoff = min(backoff * 2, self.reconnect_max_s)
                continue
            self._stream = stream
            self._deframer = Deframer()
            try:
                self._session(stream)
                backoff = self.reconnect_min_s
            except ConnectionError as e:
                if not self._stop.is_set():
                    self._set_state("lost", str(e))
            except Exception as e:  # noqa: BLE001
                log.exception("mesh radio worker error")
                self._set_state("lost", f"{type(e).__name__}: {e}")
            finally:
                with self._wlock:
                    self._stream = None
                stream.close()
            self._stop.wait(backoff)
            backoff = min(backoff * 2, self.reconnect_max_s)

    def _session(self, stream) -> None:
        self._set_state("configuring")
        # Wake the device's serial API, then ask for its config: the radio only forwards
        # mesh packets to the serial client after want_config_id.
        stream.send(bytes([START2]) * 32)
        time.sleep(0.1)
        self._config_id = random.randint(1, 0x7FFFFFFF)
        self._write(frame(encode_want_config(self._config_id)))
        started = last_hb = time.monotonic()
        while not self._stop.is_set():
            data = stream.recv(1024)
            now = time.monotonic()
            if data:
                for fr in self._deframer.feed(data):
                    self.rx_frames += 1
                    try:
                        self._handle(fr)
                    except ValueError:
                        log.debug("malformed FromRadio frame ignored")
            if self.state == "configuring" and now - started > self.config_timeout_s:
                raise ConnectionError("radio did not answer the Meshtastic config request "
                                      "(wrong port, or not Meshtastic firmware?)")
            if now - last_hb >= self.heartbeat_s:
                last_hb = now
                self._write(frame(encode_heartbeat()))

    def _handle(self, fr: bytes) -> None:
        kind, val = decode_fromradio(fr)
        if kind == "my_info":
            self.my_node = val
        elif kind == "metadata":
            self.firmware = str(val)
        elif kind == "config_complete" and val == self._config_id:
            self._set_state("ready")
        elif kind == "rebooted":
            raise ConnectionError("radio rebooted")
        elif kind == "queue_status":
            self.queue_free = val.get("free")
        elif kind == "packet":
            p: RxPacket = val
            if p.portnum == PORT_ROUTING and p.request_id and self.on_routing:
                err = decode_routing_error(p.payload)
                try:
                    self.on_routing(p.request_id, -1 if err is None else err)
                except Exception:  # noqa: BLE001
                    log.exception("routing callback failed")
            elif p.portnum == PORT_ADMIN and self.on_admin:
                try:
                    self.on_admin(p)
                except Exception:  # noqa: BLE001
                    log.exception("admin callback failed")
            elif p.portnum == PORT_PRIVATE and self.state == "ready":
                self.rx_private += 1
                try:
                    self.on_packet(p)
                except Exception:  # noqa: BLE001
                    log.exception("mesh packet callback failed")
