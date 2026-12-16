"""LoRa (Meshtastic) backup link: protocol, radio codec, Pi command safety, end to end."""

from __future__ import annotations

import os
import queue
import sys
import threading
import time

import pytest

from x500fs.core.mesh import proto
from x500fs.core.observations import ObservationStore
from x500fs.core.session import SessionLog
from x500fs.pi_tools import mesh as pimesh
from x500fs.sim.mock_mavlink import MockAutopilot
from x500fs.transport import meshtastic as mt
from x500fs.transport.mesh_ground import MeshGround
from x500fs.transport.streams import TcpStream


def wait_for(pred, timeout=10.0, step=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()


# ---------------------------------------------------------------------------- protocol
def test_telem_roundtrip_and_unknown_values():
    key = proto.new_key()
    t = proto.Telem(vehicle_link=True, armed=True, custom_mode=4, system_status=4, hb_age_s=0.7, lat=32.0853,
                    lon=34.7818, rel_alt_m=-1.5, groundspeed_ms=3.21, heading_deg=359.99, climb_ms=-0.4,
                    batt_v=15.234, batt_pct=55, batt_a=12.3, gps_fix=3, satellites=14, ekf_flags=0x2A7,
                    landed_state=2, pi_temp_c=61.3, lte=1, tailscale_up=False, gcs_age_s=42,
                    commands_enabled=True, reply_to=123456)
    pkt = proto.pack(key, proto.T_TELEM, 7, 9, proto.encode_telem(t))
    assert len(pkt) <= proto.MAX_PAYLOAD
    got = proto.unpack(key, pkt)
    assert (got.ptype, got.sid, got.seq) == (proto.T_TELEM, 7, 9)
    d = proto.decode_telem(got.body)
    assert d.armed is True and d.custom_mode == 4 and d.landed_state == 2 and d.commands_enabled
    assert abs(d.lat - 32.0853) < 1e-6 and abs(d.lon - 34.7818) < 1e-6
    assert d.rel_alt_m == -1.5 and d.batt_v == 15.234 and d.batt_pct == 55 and d.gcs_age_s == 42
    assert d.reply_to == 123456 and d.lte == 1
    empty = proto.decode_telem(proto.encode_telem(proto.Telem()))
    assert empty.armed is None and empty.lat is None and empty.batt_v is None and empty.batt_pct is None
    assert empty.gps_fix is None and empty.gcs_age_s is None and empty.landed_state is None


def test_authentication_rejects_tamper_and_wrong_key():
    key = proto.new_key()
    pkt = bytearray(proto.pack(key, proto.T_COMMAND, 1, 5, proto.encode_command(proto.Command(proto.CMD_RTL))))
    with pytest.raises(proto.BadTag):
        proto.unpack(proto.new_key(), bytes(pkt))
    pkt[10] ^= 1
    with pytest.raises(proto.BadTag):
        proto.unpack(key, bytes(pkt))
    with pytest.raises(proto.ProtoError):
        proto.parse_key("00" * 32)
    with pytest.raises(proto.ProtoError):
        proto.parse_key("abcd")
    k = proto.new_key()
    assert proto.parse_key(k.hex().upper()) == k


def test_counter_never_below_wall_clock_and_strictly_increasing():
    c = proto.Counter(last=5, _now=lambda: 1_800_000_000)
    assert c.next() == 1_800_000_000
    assert c.next() == 1_800_000_001
    c2 = proto.Counter(last=2_000_000_000, _now=lambda: 1_800_000_000)
    assert c2.next() == 2_000_000_001


# ---------------------------------------------------------------------------- meshtastic codec
def test_deframer_separates_frames_from_debug_log():
    d = mt.Deframer()
    f1 = mt.frame(mt.encode_want_config(77))
    data = b"INFO boot\n" + f1 + b"DEBUG x\n" + mt.frame(mt.encode_heartbeat())
    frames = []
    for i in range(0, len(data), 3):          # arbitrary chunking
        frames += d.feed(data[i:i + 3])
    assert len(frames) == 2 and frames[0] == mt.encode_want_config(77)
    assert list(d.log_lines) == ["INFO boot", "DEBUG x"]


def test_fromradio_packet_decode_with_negative_rssi():
    data = mt.f_varint(1, mt.PORT_PRIVATE) + mt.f_bytes(2, b"hello")
    mp = (mt.f_fixed32(1, 0xA1B2C3D4) + mt.f_fixed32(2, 0xFFFFFFFF) + mt.f_bytes(4, data) + mt.f_fixed32(6, 99)
          + mt._key(8, 5) + __import__("struct").pack("<f", -7.25) + mt.f_varint(9, 2) + mt.f_varint(12, -97)
          + mt.f_varint(15, 3))
    kind, p = mt.decode_fromradio(mt.f_bytes(2, mp))
    assert kind == "packet"
    assert p.from_node == 0xA1B2C3D4 and p.portnum == mt.PORT_PRIVATE and p.payload == b"hello"
    assert p.rx_rssi == -97 and p.rx_snr == -7.25 and p.hops == 1 and p.packet_id == 99
    assert mt.parse_node_id("!a1b2c3d4") == 0xA1B2C3D4 and mt.parse_node_id("") is None
    with pytest.raises(ValueError):
        mt.parse_node_id("!zz")


# ---------------------------------------------------------------------------- fake radios
class FakeAir:
    """Two Meshtastic radios on one channel. Each end is a ByteStream speaking the serial API."""

    def __init__(self):
        self.ends: list[FakeDevice] = []
        self.on_air: list[tuple[int, bytes]] = []    # (from node, payload) for replay tests
        self.drop = False

    def device(self, node: int) -> "FakeDevice":
        d = FakeDevice(self, node)
        self.ends.append(d)
        return d

    def transmit(self, src: "FakeDevice", mp: dict) -> None:
        self.on_air.append((src.node, mp["payload"]))
        if self.drop:
            return
        for d in self.ends:
            if d is not src and (mp["to"] in (mt.BROADCAST, d.node)):
                d.deliver(src.node, mp["payload"])
        if mp["want_ack"] and mp["id"]:
            src.routing_ack(mp["id"])


class FakeDevice:
    def __init__(self, air: FakeAir, node: int):
        self.air, self.node = air, node
        self.description = f"fake:{node:08x}"
        self.rx: queue.Queue = queue.Queue()
        self.deframer = mt.Deframer()
        self.closed = False

    # ByteStream (host side)
    def recv(self, n):
        if self.closed:
            raise ConnectionError("closed")
        try:
            return self.rx.get(timeout=0.05)
        except queue.Empty:
            return None

    def send(self, data):
        for fr in self.deframer.feed(data):
            f = mt.parse_fields(fr)
            if 3 in f:
                self._out(mt.f_bytes(3, mt.f_varint(1, self.node)))
                self._out(mt.f_bytes(13, mt.f_bytes(1, b"2.6.0-fake")))
                self._out(mt.f_varint(7, f[3][-1]))
            elif 1 in f:
                p = mt.parse_fields(f[1][-1])
                dec = mt.parse_fields(p[4][-1])
                self.air.transmit(self, {"to": mt._u32(p[2][-1]), "payload": dec[2][-1],
                                         "id": mt._u32(p[6][-1]) if 6 in p else 0, "want_ack": 10 in p})

    def close(self):
        self.closed = True

    # radio side
    def _out(self, fromradio: bytes):
        self.rx.put(bytes([mt.START1, mt.START2, len(fromradio) >> 8, len(fromradio) & 0xFF]) + fromradio)

    def deliver(self, from_node: int, payload: bytes, port: int = mt.PORT_PRIVATE):
        data = mt.f_varint(1, port) + mt.f_bytes(2, payload)
        mp = (mt.f_fixed32(1, from_node) + mt.f_fixed32(2, self.node) + mt.f_bytes(4, data)
              + mt.f_varint(12, -88) + mt.f_varint(9, 3) + mt.f_varint(15, 3))
        self._out(mt.f_bytes(2, mp))

    def routing_ack(self, request_id: int):
        data = mt.f_varint(1, mt.PORT_ROUTING) + mt.f_bytes(2, mt.f_varint(3, 0)) + mt.f_fixed32(6, request_id)
        self._out(mt.f_bytes(2, mt.f_fixed32(1, self.node) + mt.f_bytes(4, data)))


# ---------------------------------------------------------------------------- Pi safety (units)
class _Msg:
    def __init__(self, mtype, **kw):
        self._t = mtype
        self.__dict__.update(kw)

    def get_type(self):
        return self._t


def test_guard_allows_only_the_closed_command_set():
    lim = pimesh.Limits(2, 30)
    ok = [
        _Msg("COMMAND_LONG", command=512, param1=33.0),
        _Msg("COMMAND_LONG", command=176, param1=1.0, param2=6.0),
        _Msg("COMMAND_LONG", command=400, param1=0.0, param2=0.0),
        _Msg("COMMAND_LONG", command=400, param1=1.0, param2=0.0),
        _Msg("COMMAND_LONG", command=22, param7=10.0),
        _Msg("SET_POSITION_TARGET_GLOBAL_INT", coordinate_frame=6, type_mask=pimesh.POS_ONLY_MASK, alt=12.0),
    ]
    for m in ok:
        pimesh.guard(m, lim)
    bad = [
        _Msg("HEARTBEAT"), _Msg("RC_CHANNELS_OVERRIDE"), _Msg("MANUAL_CONTROL"), _Msg("PARAM_SET"),
        _Msg("SET_MODE"),
        _Msg("COMMAND_LONG", command=400, param1=0.0, param2=21196.0),       # force disarm
        _Msg("COMMAND_LONG", command=400, param1=1.0, param2=2989.0),        # force arm
        _Msg("COMMAND_LONG", command=176, param1=1.0, param2=3.0),           # AUTO not allowed
        _Msg("COMMAND_LONG", command=176, param1=0.0, param2=6.0),
        _Msg("COMMAND_LONG", command=22, param7=31.0),
        _Msg("COMMAND_LONG", command=22, param7=0.5),
        _Msg("COMMAND_LONG", command=246, param1=1.0),                       # reboot
        _Msg("COMMAND_LONG", command=401),
        _Msg("SET_POSITION_TARGET_GLOBAL_INT", coordinate_frame=6, type_mask=pimesh.POS_ONLY_MASK, alt=99.0),
        _Msg("SET_POSITION_TARGET_GLOBAL_INT", coordinate_frame=6, type_mask=0, alt=10.0),
    ]
    for m in bad:
        with pytest.raises(pimesh.ForbiddenMessage):
            pimesh.guard(m, lim)


def test_port_check_refuses_the_flight_controller(tmp_path):
    byid = tmp_path / "by-id"
    byid.mkdir()
    fc_dev, radio_dev = tmp_path / "ttyACM0", tmp_path / "ttyACM1"
    fc_dev.write_text("")
    radio_dev.write_text("")
    os.symlink(fc_dev, byid / "usb-Holybro_Pixhawk6C_123-if00")
    os.symlink(radio_dev, byid / "usb-LilyGO_T-Echo_ABC-if00")
    glob_ = "usb-Holybro_Pixhawk6C_*-if00"
    pimesh.check_port(str(byid / "usb-LilyGO_T-Echo_ABC-if00"), glob_, str(byid))
    for bad in (str(fc_dev), str(byid / "usb-Holybro_Pixhawk6C_123-if00"), ""):
        with pytest.raises(ValueError):
            pimesh.check_port(bad, glob_, str(byid))


def test_counter_file_rejects_replay_and_survives_restart(tmp_path):
    c = pimesh.CounterFile(tmp_path / "s" / "counter")
    assert c.accept(10) and not c.accept(10) and not c.accept(3) and c.accept(11)
    assert not pimesh.CounterFile(tmp_path / "s" / "counter").accept(11)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes; the Pi side runs on Linux only")
def test_key_file_permissions(tmp_path):
    p = str(tmp_path / "mesh.key")
    k = proto.new_key()
    fp = pimesh.write_key(p, k.hex())
    assert oct(os.stat(p).st_mode & 0o777) == "0o600" and fp == proto.key_fingerprint(k)
    assert pimesh.read_key(p) == k
    os.chmod(p, 0o644)
    with pytest.raises(PermissionError):
        pimesh.read_key(p)


# ---------------------------------------------------------------------------- end to end
PI_NODE, GCS_NODE = 0x0000A001, 0x0000B002


class Rig:
    def __init__(self, tmp_path, commands_enabled=True, gcs_key=None):
        self.ap = MockAutopilot(flight_model=True).start()
        self.limits = pimesh.Limits(2, 30)
        self.vehicle = pimesh.VehicleLink(lambda: TcpStream("127.0.0.1", self.ap.port), sysid=246, compid=27,
                                          target_sysid=0, limits=self.limits, request_interval_s=0.5)
        self.key = proto.new_key()
        self.air = FakeAir()
        pi_dev, gcs_dev = self.air.device(PI_NODE), self.air.device(GCS_NODE)
        cfg = pimesh.MeshConfig(interval_s=0.5, idle_interval_s=0.5, commands_enabled=commands_enabled,
                                status_min_gap_s=0.0)
        self.svc = pimesh.MeshPiService(self.key, cfg, self.vehicle,
                                        pimesh.CommandExecutor(self.vehicle, self.limits),
                                        pimesh.CounterFile(tmp_path / "counter"), sysfs_root=str(tmp_path),
                                        session_file=tmp_path / "session")
        self.pi_radio = mt.MeshRadio(lambda: pi_dev, on_packet=self.svc.on_packet, name="pi-radio")
        self.store = ObservationStore(simulated=False)
        self.texts: list[dict] = []

        def factory(**cb):
            return mt.MeshRadio(lambda: gcs_dev, name="gcs-radio", **cb)
        self.ground = MeshGround(self.store, SessionLog(), key=gcs_key or self.key, radio_factory=factory,
                                 dest=PI_NODE, on_text=self.texts.append)
        self.vehicle.start()
        self.pi_radio.start()
        threading.Thread(target=self.svc.run, args=(self.pi_radio,), daemon=True).start()
        self.ground.start()

    def telem(self):
        o = self.store.get("mesh.telem")
        return o.value if o else None

    def wait_vehicle(self):
        assert wait_for(lambda: (t := self.telem()) and t["vehicle_link"] and t["landed_state"] == 1, 15)

    def command(self, cmd, alt=None, timeout=15):
        self.wait_fresh()
        counter = self.ground.send_command(cmd, alt)
        res = wait_for(lambda: (c := self.store.get("mesh.cmd")) and c.value["counter"] == counter
                       and c.value.get("final") and c.value, timeout)
        assert res, f"no final result for {proto.COMMANDS[cmd]}"
        return res

    def wait_fresh(self):
        n = (self.store.get("mesh.telem").value["pi_seq"]) if self.store.get("mesh.telem") else 0
        wait_for(lambda: self.telem() and self.telem()["pi_seq"] > n, 5)

    def stop(self):
        self.svc.stop()
        self.ground.stop()
        self.pi_radio.stop()
        self.vehicle.stop()
        self.ap.stop()


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    yield r
    r.stop()


def test_end_to_end_telemetry_status_and_flight_commands(rig):
    rig.wait_vehicle()
    t = rig.telem()
    assert t["armed"] is False and t["radio"]["rssi"] == -88 and t["radio"]["from"] == mt.node_str(PI_NODE)
    assert t["lat"] == pytest.approx(32.0) and t["gps_fix"] == 3 and t["gcs_age_s"] is not None
    # status request is answered with reply_to and measured
    rig.ground.request_status()
    assert wait_for(lambda: rig.telem().get("status_rtt_s") is not None, 5)

    # disarm while already disarmed is harmless; RTL while disarmed is refused by the Pi
    assert rig.command(proto.CMD_RTL)["state"] == "PRECONDITION"
    with pytest.raises(ValueError):                              # beyond MESH_MAX_ALT: refused on the laptop
        rig.ground.send_command(proto.CMD_ARM_TAKEOFF, 31.0)
    t = rig.store.get("mesh.telem").value                       # ... and on the Pi, if the laptop is bypassed
    counter, _ = rig.ground._send(proto.T_COMMAND, proto.encode_command(
        proto.Command(proto.CMD_ARM_TAKEOFF, 3100, t["pi_sid"], t["pi_seq"])), want_ack=True)
    rig.ground._cmd = {"counter": counter, "cmd_name": "ARM_TAKEOFF", "results": [], "sent_wall": time.time()}
    res = wait_for(lambda: (c := rig.store.get("mesh.cmd")) and c.value["counter"] == counter
                   and c.value.get("final") and c.value, 10)
    assert res["state"] == "BAD_ARG" and not rig.ap.armed

    res = rig.command(proto.CMD_ARM_TAKEOFF, 12.0)
    assert res["state"] == "OK", res
    assert rig.ap.armed and rig.ap.mode == 4 and rig.ap.landed_state == 2 and rig.ap.rel_alt_m == 12.0
    assert res["radio_ack"] == "NONE"
    assert [r["result_name"] for r in res["results"]] == ["RECEIVED", "OK"]

    # disarm in the air is refused (never forced)
    assert wait_for(lambda: rig.telem()["landed_state"] == 2, 5)
    res = rig.command(proto.CMD_DISARM)
    assert res["state"] == "PRECONDITION" and rig.ap.armed

    res = rig.command(proto.CMD_SET_ALT, 20.0)
    assert res["state"] == "OK", res
    assert wait_for(lambda: rig.ap.rel_alt_m == 20.0, 3)

    assert rig.command(proto.CMD_LOITER)["state"] == "OK" and rig.ap.mode == 5
    assert rig.command(proto.CMD_RTL)["state"] == "OK" and rig.ap.mode == 6

    rig.ap.refuse_modes.add(9)
    res = rig.command(proto.CMD_LAND)
    assert res["state"] == "FC_REJECTED" and res["results"][-1]["mav_result"] == 4

    rig.ap.landed_state = 1
    assert wait_for(lambda: rig.telem()["landed_state"] == 1, 5)
    assert rig.command(proto.CMD_DISARM)["state"] == "OK" and not rig.ap.armed

    # Everything the Pi sent to the autopilot came from 246/27 and passed the allowlist: no HEARTBEAT,
    # no forced arm/disarm, nothing else.
    sent = [(s, c, t, f) for s, c, t, f in rig.ap.received if (s, c) == (246, 27)]
    assert {t for _, _, t, _ in sent} <= {"COMMAND_LONG", "SET_POSITION_TARGET_GLOBAL_INT"}
    cmds = {f["command"] for _, _, t, f in sent if t == "COMMAND_LONG"}
    assert cmds <= {512, 176, 400, 22}
    assert all(f["param2"] == 0 for _, _, t, f in sent if t == "COMMAND_LONG" and f["command"] == 400)


def test_replayed_and_forged_commands_are_rejected(rig):
    rig.wait_vehicle()
    res = rig.command(proto.CMD_ARM_TAKEOFF, 10.0)
    assert res["state"] == "OK"
    rig.ap.landed_state = 1
    assert wait_for(lambda: rig.telem()["landed_state"] == 1, 5)
    rig.ap.armed = False
    assert wait_for(lambda: rig.telem()["armed"] is False, 5)
    # an attacker re-transmits the captured ARM+TAKEOFF packet
    captured = [p for n, p in rig.air.on_air if n == GCS_NODE and proto.unpack(rig.key, p).ptype == proto.T_COMMAND]
    gcs_dev = rig.air.ends[0]
    before = rig.svc.stats["replay"]
    gcs_dev.deliver(GCS_NODE, captured[-1])
    assert wait_for(lambda: rig.svc.stats["replay"] == before + 1, 3)
    time.sleep(1.0)
    assert not rig.ap.armed
    # a packet signed with another key
    forged = proto.pack(proto.new_key(), proto.T_COMMAND, 1, 4_000_000_000,
                        proto.encode_command(proto.Command(proto.CMD_ARM_TAKEOFF, 1000, rig.svc.sid, rig.svc.seq)))
    gcs_dev.deliver(GCS_NODE, forged)
    assert wait_for(lambda: rig.svc.stats["bad_tag"] == 1, 3)
    # a correctly signed command that refers to telemetry from another Pi session (stale)
    stale = proto.pack(rig.key, proto.T_COMMAND, 1, 4_000_000_001,
                       proto.encode_command(proto.Command(proto.CMD_ARM_TAKEOFF, 1000, rig.svc.sid ^ 1, 1)))
    gcs_dev.deliver(GCS_NODE, stale)
    time.sleep(1.0)
    assert not rig.ap.armed
    assert any(proto.unpack(rig.key, p).ptype == proto.T_CMD_RESULT and
               proto.decode_result(proto.unpack(rig.key, p).body).result == proto.R_STALE
               for n, p in rig.air.on_air if n == PI_NODE)


def test_commands_disabled_on_pi(tmp_path):
    r = Rig(tmp_path, commands_enabled=False)
    try:
        r.wait_vehicle()
        assert r.telem()["commands_enabled"] is False
        assert "MESH_COMMANDS" in (r.ground.command_ready() or "")
        # even a direct, correctly signed command is answered DISABLED
        r.ground.command_ready = lambda: None
        assert r.command(proto.CMD_ARM_TAKEOFF, 10.0)["state"] == "DISABLED"
        assert not r.ap.armed
    finally:
        r.stop()


def test_wrong_key_on_laptop_shows_nothing(tmp_path):
    r = Rig(tmp_path, gcs_key=proto.new_key())
    try:
        assert wait_for(lambda: (s := r.store.get("mesh.stats")) and s.value["bad_tag"] >= 2, 10)
        assert r.store.get("mesh.telem") is None
    finally:
        r.stop()


# ---------------------------------------------------------------------------- app integration
def test_checks_not_applicable_when_disabled_and_pass_with_fresh_telemetry():
    from helpers import drone
    from x500fs.core import profile as profile_mod
    from x500fs.core.checks import Ctx, evaluate

    prof, _ = profile_mod.load("flight", None)
    store = ObservationStore(simulated=False)
    res = {r.check_id: r for r in evaluate(Ctx(store.snapshot(), prof, drone()))}
    assert res["link.lora_radio"].status.value == "NOT_APPLICABLE"
    assert res["link.lora_peer"].status.value == "NOT_APPLICABLE"
    store.put("mesh.radio", {"state": "ready", "port": "COM5", "my_node_str": "!0000b002"}, "LoRa", simulated=False)
    store.put("mesh.stats", {"telem": 3, "lost": 0, "bad_tag": 0}, "LoRa", simulated=False)
    t = proto.decode_telem(proto.encode_telem(proto.Telem(vehicle_link=True, armed=False))).to_dict()
    store.put("mesh.telem", {**t, "radio": {"rssi": -90, "snr": 5.0, "hops": 0}}, "LoRa", simulated=False)
    res = {r.check_id: r for r in evaluate(Ctx(store.snapshot(), prof, drone(mesh_enabled=True)))}
    assert res["link.lora_radio"].status.value == "PASS"
    assert res["link.lora_peer"].status.value == "PASS"
    store.put("mesh.telem", {**t, "radio": {"rssi": -125, "snr": -15.0}}, "LoRa", simulated=False)
    res = {r.check_id: r for r in evaluate(Ctx(store.snapshot(), prof, drone(mesh_enabled=True)))}
    assert res["link.lora_peer"].status.value == "WARN"


def test_simulation_mode_carries_lora_and_never_executes(tmp_path):
    from x500fs.controller import Controller
    from x500fs.settings import SettingsStore

    st = SettingsStore(tmp_path)
    s = st.load()
    s.simulation = True
    s.mesh.enabled = True
    s.mesh.commands_enabled = True
    st.save(s)
    ctl = Controller(st)
    ctl.connect()
    try:
        assert wait_for(lambda: ctl.store.get("mesh.telem"), 10)
        assert ctl.store.get("mesh.telem").source.startswith("SIM")
        assert wait_for(lambda: ctl.mesh_command_ready() is None, 5)
        assert ctl.mesh_command(proto.CMD_RTL) is None
        res = wait_for(lambda: (c := ctl.store.get("mesh.cmd")) and c.value.get("final") and c.value, 10)
        assert res["state"] == "SIMULATED"
        assert st.load().mesh.last_counter > 0
    finally:
        ctl.disconnect()


# ---------------------------------------------------------------------------- second-pass fixes
def test_session_ids_increase_across_restarts(tmp_path):
    f = tmp_path / "session"
    a = pimesh.next_session_id(f)
    b = pimesh.next_session_id(f)
    assert b == a + 1 and a >= int(time.time()) - 5
    f.write_text("4000000000")
    assert pimesh.next_session_id(f) == 4000000001


def test_laptop_rejects_packets_from_an_older_pi_session():
    key = proto.new_key()
    store = ObservationStore(simulated=False)
    g = MeshGround(store, SessionLog(), key=key, radio_factory=lambda **cb: None)

    def rx(sid, seq):
        body = proto.encode_telem(proto.Telem(vehicle_link=True, armed=False, rel_alt_m=float(sid % 100)))
        g._on_packet(mt.RxPacket(1, 2, 0, mt.PORT_PRIVATE, proto.pack(key, proto.T_TELEM, sid, seq, body),
                                 seq, None, 1.0, -90, 3, 3))
    rx(1000, 5)
    rx(1001, 1)                                   # Pi restarted: newer session accepted
    assert store.get("mesh.telem").value["pi_sid"] == 1001 and g.stats["pi_restarts"] == 1
    rx(1000, 99)                                  # replay from the old session: rejected
    assert store.get("mesh.telem").value["pi_sid"] == 1001 and g.stats["old_session"] == 1
    rx(1001, 1)                                   # duplicate within the session
    assert g.stats["duplicates"] == 1


def test_altitude_limits_travel_in_telemetry_and_are_enforced_on_the_laptop(rig):
    rig.wait_vehicle()
    t = rig.telem()
    assert (t["alt_min_m"], t["alt_max_m"]) == (2, 30)
    rig.wait_fresh()
    with pytest.raises(ValueError):
        rig.ground.send_command(proto.CMD_ARM_TAKEOFF, 45.0)
    assert not rig.ap.armed


def test_second_command_while_one_runs_is_busy_not_queued(rig):
    rig.wait_vehicle()
    gate = threading.Event()
    real = rig.svc.executor.execute

    def slow(c, counter):
        gate.wait(5)
        return real(c, counter)
    rig.svc.executor.execute = slow
    rig.wait_fresh()
    first = rig.ground.send_command(proto.CMD_DISARM)
    assert wait_for(lambda: rig.svc._busy.is_set(), 5)
    rig.ground._cmd["sent_wall"] -= 10            # past the laptop's double-click guard
    second = rig.ground.send_command(proto.CMD_RTL)
    res = wait_for(lambda: (c := rig.store.get("mesh.cmd")) and c.value["counter"] == second
                   and c.value.get("final") and c.value, 10)
    assert res["state"] == "BUSY"
    gate.set()
    assert first < second


def test_refused_arm_reports_prearm_reason(rig):
    rig.wait_vehicle()
    rig.ap.refuse_arm = True
    rig.ap.prearm_texts = ["PreArm: Compass not calibrated"]
    orig = rig.ap._flight_command

    def with_text(ap, m):
        if m.command == 400 and int(m.param1) == 1:
            ap.statustext_send(2, b"PreArm: Compass not calibrated", 0, 0)
        orig(ap, m)
    rig.ap._flight_command = with_text
    res = rig.command(proto.CMD_ARM_TAKEOFF, 10.0)
    assert res["state"] == "FC_REJECTED" and "Compass not calibrated" in res["results"][-1]["text"]
    assert not rig.ap.armed


def test_failed_radio_send_does_not_consume_a_sequence_number(tmp_path):
    class DeadRadio:
        ready = True

        def send_private(self, *a, **k):
            raise ConnectionError("unplugged")
    svc = pimesh.MeshPiService(proto.new_key(), pimesh.MeshConfig(), None,
                               pimesh.CommandExecutor(None, pimesh.Limits()), pimesh.CounterFile(tmp_path / "c"))
    svc.radio = DeadRadio()
    assert svc._send(proto.T_TEXT, proto.encode_text(4, "x")) is None and svc.seq == 0


# ---------------------------------------------------------------------------- LoRa-only connection mode
def _lora_store(**telem):
    store = ObservationStore(simulated=False)
    store.put("mesh.radio", {"state": "ready", "port": "COM5", "my_node_str": "!0000b002"}, "LoRa", simulated=False)
    store.put("mesh.stats", {"telem": 3, "lost": 0, "bad_tag": 0}, "LoRa", simulated=False)
    base = dict(vehicle_link=True, armed=False, custom_mode=5, landed_state=1, gps_fix=3, satellites=14,
                ekf_flags=0x3FF & ~0x80, batt_v=16.4, batt_pct=95, batt_a=0.8, lte=1, pi_temp_c=50.0)
    base.update(telem)
    t = proto.decode_telem(proto.encode_telem(proto.Telem(**base))).to_dict()
    store.put("mesh.telem", {**t, "radio": {"rssi": -90, "snr": 5.0, "hops": 0}}, "LoRa", simulated=False)
    return store


def _eval(store, **kw):
    from helpers import drone
    from x500fs.core import profile as profile_mod
    from x500fs.core.checks import Ctx, evaluate
    from x500fs.core.status import aggregate

    prof, _ = profile_mod.load("flight", None)
    res = evaluate(Ctx(store.snapshot(), prof, drone(mesh_enabled=True, **kw)))
    return {r.check_id: r for r in res}, aggregate(res)


def test_lora_only_evaluation_uses_lora_checks_and_never_passes():
    from x500fs.core.checks.base import LORA_ONLY

    res, overall = _eval(_lora_store(), evaluator="lora_only")
    for cid, r in res.items():
        assert not r.critical
        if cid not in LORA_ONLY:
            assert r.status.value == "NOT_APPLICABLE", cid
    for cid in ("lora.vehicle", "lora.gps", "lora.ekf"):
        assert res[cid].status.value == "PASS", (cid, res[cid].explanation)
    assert res["lora.cellular"].status.value == "WARN"                 # LTE down
    assert res["lora.battery"].status.value == "UNKNOWN"               # flight profile has no cell count
    assert overall.status.value != "PASS" and overall.status.value != "PASS_WITH_WARNINGS"


def test_lora_checks_use_full_check_thresholds_and_staleness(monkeypatch):
    res, _ = _eval(_lora_store(gps_fix=2, ekf_flags=0x01, vehicle_link=False), evaluator="lora_only")
    assert res["lora.gps"].status.value == "FAIL"                      # gps.fix min_fix_type = 3
    assert res["lora.ekf"].status.value == "FAIL"                      # ekf.status required flags
    assert res["lora.vehicle"].status.value == "FAIL"
    store = _lora_store()
    real = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: real() + 120)
    snap_res, _ = _eval(store, evaluator="lora_only")
    assert snap_res["lora.gps"].status.value == "UNKNOWN"              # stale telemetry is never "passed"


def test_lora_checks_not_applicable_in_full_mode():
    res, _ = _eval(_lora_store())
    assert all(res[c].status.value == "NOT_APPLICABLE" for c in res if c.startswith("lora."))


def test_lora_only_connect_refused_without_setup(tmp_path, monkeypatch):
    from x500fs import credentials
    from x500fs.controller import Controller, Listener
    from x500fs.settings import SettingsStore

    notices = []

    class Rec(Listener):
        def on_notice(self, level, text):
            notices.append((level, text))
    st = SettingsStore(tmp_path)
    ctl = Controller(st, Rec())
    ctl.connect_lora_only()                                            # LoRa disabled
    assert not ctl.connected and notices[-1][0] == "error"
    ctl.settings.mesh.enabled, ctl.settings.mesh.port = True, "COM5"
    monkeypatch.setattr(credentials, "get", lambda ident: None)
    ctl.connect_lora_only()                                            # no shared key
    assert not ctl.connected and "מפתח" in notices[-1][1]
    assert not ctl.settings.is_configured()                            # ... yet no Pi address is ever required


def test_lora_only_simulation_shows_only_lora_and_upgrades(tmp_path):
    from x500fs.controller import Controller
    from x500fs.settings import SettingsStore

    st = SettingsStore(tmp_path)
    s = st.load()
    s.simulation = True
    s.mesh.enabled = True
    s.mesh.commands_enabled = True
    st.save(s)
    ctl = Controller(st)
    ctl.connect_lora_only()
    try:
        assert ctl.connected and ctl.lora_only
        assert wait_for(lambda: ctl.store.get("mesh.telem"), 10)
        assert ctl.store.get("mav.msg.HEARTBEAT") is None              # nothing but LoRa reaches this computer
        assert ctl.store.get("pi.ssh") is None
        assert not ctl.camera_gate().allowed
        assert ctl.drone_config().evaluator == "lora_only"
        results, overall, _ = ctl.evaluate()
        assert overall.status.value not in ("PASS", "PASS_WITH_WARNINGS")
        assert {r.check_id: r for r in results}["lora.vehicle"].status.value == "PASS"
        assert ctl.mesh_command(proto.CMD_RTL) is None
        res = wait_for(lambda: (c := ctl.store.get("mesh.cmd")) and c.value.get("final") and c.value, 10)
        assert res["state"] == "SIMULATED"
        assert ctl.upgrade_available()                                 # simulated Pi reports LTE + Tailscale up
        ctl.upgrade_to_full()
        assert not ctl.lora_only and ctl.drone_config().evaluator == "desktop"
        assert wait_for(lambda: ctl.store.get("mav.msg.HEARTBEAT"), 10)
        assert ctl.mesh_active()                                       # the LoRa link keeps running
    finally:
        ctl.disconnect()
    assert not ctl.lora_only


def test_lora_only_report_is_marked(tmp_path):
    from x500fs.controller import Controller
    from x500fs.settings import SettingsStore

    st = SettingsStore(tmp_path)
    s = st.load()
    s.simulation, s.mesh.enabled, s.reports_dir = True, True, str(tmp_path / "r")
    st.save(s)
    ctl = Controller(st)
    ctl.connect_lora_only()
    try:
        jp, hp = ctl.export_report(tmp_path / "r")
    finally:
        ctl.disconnect()
    assert "חיבור LoRa בלבד" in hp.read_text(encoding="utf-8")
    assert '"lora_only": true' in jp.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------- T-Echo shutdown (admin)
def test_admin_packet_encoding_and_dispatch():
    pkt = mt.parse_fields(mt.encode_packet(b"x", to=0x74412A6E, portnum=mt.PORT_ADMIN, packet_id=5,
                                           want_ack=True, want_response=True, pki_encrypted=True))
    mp = mt.parse_fields(pkt[1][-1])
    data = mt.parse_fields(mp[4][-1])
    assert mp[17] == [1] and mp[10] == [1] and data[1] == [mt.PORT_ADMIN] and data[3] == [1]
    plain = mt.parse_fields(mt.parse_fields(mt.encode_packet(b"x"))[1][-1])
    assert 17 not in plain and 3 not in mt.parse_fields(plain[4][-1])
    assert mt.parse_fields(mt.encode_admin_session_key_request()) == {5: [8]}
    sd = mt.parse_fields(mt.encode_admin_shutdown(5, b"K" * 8))
    assert sd[98] == [5] and sd[101] == [b"K" * 8]
    assert 101 not in mt.parse_fields(mt.encode_admin_shutdown(5, None))
    assert mt.decode_admin_passkey(mt.f_bytes(6, b"") + mt.f_bytes(101, b"pk")) == b"pk"
    assert mt.decode_admin_passkey(b"\xff") is None

    got = []
    r = mt.MeshRadio(lambda: None, on_packet=lambda p: got.append(("private", p)),
                     on_admin=lambda p: got.append(("admin", p)))
    data = mt.f_varint(1, mt.PORT_ADMIN) + mt.f_bytes(2, mt.f_bytes(101, b"pk")) + mt.f_fixed32(6, 77)
    r._handle(mt.f_bytes(2, mt.f_fixed32(1, 0x74412A6E) + mt.f_bytes(4, data)))
    assert [k for k, _ in got] == ["admin"] and got[0][1].request_id == 77


class AdminRadio:
    """A ready local T-Echo that records admin sends; the test plays the other side."""

    def __init__(self, **cb):
        self.cb = cb
        self.ready = True
        self.my_node = 0x65D836D6
        self.sent: list[tuple[int, int, dict]] = []
        self.pid = 100

    def start(self):
        pass

    def stop(self):
        pass

    def send_admin(self, admin, *, to, channel=0):
        self.pid += 1
        self.sent.append((self.pid, to, mt.parse_fields(admin)))
        return self.pid


DRONE_TECHO = 0x74412A6E


def _admin_ground(**kw):
    store = ObservationStore(simulated=False)
    radios = []

    def factory(**cb):
        radios.append(AdminRadio(**cb))
        return radios[-1]
    g = MeshGround(store, SessionLog(), key=None, radio_factory=factory, dest=DRONE_TECHO, **kw)
    g.start()
    return g, radios[0], store


def _reply_passkey(g, frm, request_id, key=b"session-key"):
    g._on_admin(mt.RxPacket(frm, 0, 0, mt.PORT_ADMIN, mt.f_bytes(101, key), None, request_id,
                            None, None, None, None))


def test_remote_shutdown_uses_session_key_and_waits_for_ack():
    g, r, store = _admin_ground()
    assert g.shutdown_ready("remote") is None
    g.shutdown(("remote",))
    pid, to, f = r.sent[-1]
    assert to == DRONE_TECHO and f == {5: [8]}
    assert store.get("mesh.admin").value["state"] == "requesting_key"
    assert g.shutdown_ready("remote") == "בקשת כיבוי קודמת עדיין בתהליך"
    _reply_passkey(g, 0x12345678, 999)            # someone else's answer is ignored
    assert len(r.sent) == 1
    _reply_passkey(g, DRONE_TECHO, pid)
    pid2, to2, f2 = r.sent[-1]
    assert to2 == DRONE_TECHO and f2[98] == [5] and f2[101] == [b"session-key"]
    assert store.get("mesh.admin").value["state"] == "sending_shutdown"
    g._on_routing(pid2, 0)
    a = store.get("mesh.admin").value
    assert a["state"] == "done" and a["final"] and "passkey" not in a
    assert g.shutdown_ready("remote") is None


def test_remote_shutdown_refused_without_admin_key():
    g, r, store = _admin_ground()
    g.shutdown(("remote", "local"))
    _reply_passkey(g, DRONE_TECHO, r.sent[-1][0])
    g._on_routing(r.sent[-1][0], 37)
    a = store.get("mesh.admin").value
    assert a["state"] == "failed" and "admin_key" in a["error"] and "ADMIN_PUBLIC_KEY_UNAUTHORIZED" in a["error"]
    assert a["pending"] == [] and len(r.sent) == 2     # the local unit is not switched off after a failure


def test_both_switches_off_remote_then_local_with_fallback():
    g, r, store = _admin_ground()
    g.local_fallback_s = 0.1
    g.shutdown(("remote", "local"))
    assert store.get("mesh.admin").value["pending"] == ["local"]
    _reply_passkey(g, DRONE_TECHO, r.sent[-1][0])
    g._on_routing(r.sent[-1][0], 0)
    assert r.sent[-1][1] == r.my_node and r.sent[-1][2] == {5: [8]}
    # The local node gave no session key: after the fallback delay it is told without one.
    assert wait_for(lambda: len(r.sent) == 4, 3)
    _, to, f = r.sent[-1]
    assert to == r.my_node and f == {98: [5]}
    a = store.get("mesh.admin").value
    assert a["target"] == "local" and a["state"] == "done"
    assert [h["ok"] for h in a["history"]] == [True, True]


def test_remote_shutdown_times_out():
    g, r, store = _admin_ground()
    g.admin_timeout_s = 0.2
    g.shutdown(("remote",))
    assert wait_for(lambda: store.get("mesh.admin").value["state"] == "failed", 3)
    assert "לא התקבלה תשובה" in store.get("mesh.admin").value["error"]


def test_remote_shutdown_needs_a_destination_node():
    store = ObservationStore(simulated=False)
    g = MeshGround(store, SessionLog(), key=None, radio_factory=lambda **cb: AdminRadio(**cb))
    g.start()
    assert "יעד" in g.shutdown_ready("remote")
    assert g.shutdown_ready("local") is None


def test_shutdown_refused_while_armed_and_works_in_simulation(tmp_path):
    from x500fs.controller import Controller
    from x500fs.settings import SettingsStore

    st = SettingsStore(tmp_path)
    s = st.load()
    s.simulation = True
    s.mesh.enabled = True
    st.save(s)
    ctl = Controller(st)
    assert "לא פעיל" in ctl.mesh_shutdown_ready("remote")
    ctl.connect()
    try:
        assert wait_for(lambda: ctl.store.get("mesh.telem"), 10)
        t = dict(ctl.store.get("mesh.telem").value)
        ctl.store.put("mesh.telem", dict(t, armed=True), "SIM LoRa", simulated=True)
        assert "חמוש או באוויר" in ctl.mesh_shutdown_ready("both")
        assert ctl.mesh_shutdown_ready("local") is None
        ctl.store.put("mesh.telem", dict(t, armed=False, landed_state=1), "SIM LoRa", simulated=True)
        assert wait_for(lambda: ctl.mesh_shutdown_ready("both") is None, 5)
        assert ctl.mesh_shutdown("both") is None
        a = wait_for(lambda: (o := ctl.store.get("mesh.admin")) and o.value.get("target") == "local"
                     and o.value.get("final") and o.value, 10)
        assert a["state"] == "done" and [h["ok"] for h in a["history"]] == [True, True]
    finally:
        ctl.disconnect()
