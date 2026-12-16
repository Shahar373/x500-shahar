"""Application controller (Qt-free).

Owns the observation store, session log, workers and settings. UI calls are
non-blocking: anything that touches the network runs in a worker thread.
Callbacks on :class:`Listener` may arrive from worker threads; the UI bridge
re-emits them as queued Qt signals.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import credentials
from .core import profile as profile_mod
from .core.checks import Ctx, DroneConfig, evaluate
from .core.manual import ManualChecklist
from .core.mav import parse as P
from .core.observations import ObservationStore
from .core.params import all_params
from .core.report import build_report, save_report
from .core.session import SessionLog
from .core.status import aggregate
from .settings import Settings, SettingsStore
from .sim.simulator import SimDrone
from .core.mesh import proto as mesh_proto
from .transport import meshtastic as mt
from .transport.mav_ingest import MavIngest
from .transport.mesh_ground import MeshGround, SimMeshRadio
from .transport.mavlink_client import MavConfig, MavlinkClient
from .transport.pi_link import PiPoller, SshManager
from .transport.ssh import HostKeyUnknown, KnownHosts, LocalForwarder, SshAuth, SshError
from .transport.streams import SshChannelStream, TcpStream, UdpListenStream
from .transport.pi_router import RouterControl, is_down
from .transport.pi_router import password_help as router_password_help
from .transport.pi_video import PiVideoControl, password_help
from .video.worker import FfmpegWorker, SimVideoWorker, rtsp_source, srt_source

log = logging.getLogger(__name__)


class Listener:
    def on_connection_changed(self) -> None: ...
    def on_statustext(self, item: dict) -> None: ...
    def on_hostkey_unknown(self, info: dict) -> None: ...
    def on_video_frame(self) -> None: ...
    def on_video_status(self, status: dict) -> None: ...
    def on_notice(self, level: str, text: str) -> None: ...


@dataclass
class CameraGate:
    allowed: bool
    reason: str


class Controller:
    def __init__(self, settings_store: SettingsStore, listener: Listener | None = None):
        self.settings_store = settings_store
        self.listener = listener or Listener()
        self.settings: Settings = settings_store.load()
        self.profile_error: str | None = None
        self.profile = None
        self.load_profile()
        self.session = SessionLog()
        self.store = ObservationStore(simulated=self.settings.simulation)
        self.manual = ManualChecklist()
        self.statustext: deque[dict] = deque(maxlen=300)
        self.connected = False
        self.connecting_mode: str | None = None  # "live" | "simulation"
        self.lora_only = False                    # connected over the LoRa backup link only (no SSH/MAVLink)
        self._sim: SimDrone | None = None
        self._sim_air: SimDrone | None = None     # LoRa-only simulation: the vehicle behind the simulated Pi
        self._ssh: SshManager | None = None
        self._poller: PiPoller | None = None
        self._mav: MavlinkClient | None = None
        self._mesh: MeshGround | None = None
        self._video = None
        self._forwarder: LocalForwarder | None = None
        self._pending_hostkey: HostKeyUnknown | None = None
        self._lock = threading.Lock()
        self._video_lock = threading.Lock()  # _video, _video_service_started, _forwarder, _video_start_thread
        self._video_start_thread: threading.Thread | None = None
        self._router_busy = False
        self.preflight_started: float | None = None
        self.camera_info: dict | None = None
        self._video_service_started: str | None = None  # profile this app started on the Pi
        self.video_service_log: list[dict] = []
        self.video_perf: list[dict] = []
        self._perf_last_t: float | None = None

    # ------------------------------------------------------------------ settings
    @property
    def simulation(self) -> bool:
        return self.store.simulated

    def load_profile(self) -> None:
        pdir = self.settings_store.profiles_dir
        try:
            profile_mod.ensure_user_profiles(pdir)
        except OSError as e:
            log.warning("cannot create user profiles: %s", e)
        self.profile, self.profile_error = profile_mod.load(self.settings.profile_id, pdir)

    def available_profiles(self) -> list[str]:
        return profile_mod.list_profiles(self.settings_store.profiles_dir)

    def set_profile(self, profile_id: str) -> None:
        self.settings.profile_id = profile_id
        self.load_profile()
        self.save_settings()

    def save_settings(self) -> None:
        self.settings_store.save(self.settings)

    def apply_settings(self, new: Settings) -> None:
        """Replace settings (from the settings dialog). Requires reconnect to take effect."""
        # The dialog edited a copy taken earlier; the LoRa counter may have advanced meanwhile.
        new.mesh.last_counter = max(new.mesh.last_counter, self.settings.mesh.last_counter)
        self.settings = new
        self.save_settings()
        self.load_profile()
        if not self.connected:
            self.store = ObservationStore(simulated=new.simulation)

    def drone_config(self) -> DroneConfig:
        s = self.settings
        ssh = self.store.get("pi.ssh")
        return DroneConfig(
            name=s.drone_name,
            expected_hostname=s.connection.expected_hostname,
            link_path=s.connection.link_path,
            services=dict(s.pi.services),
            blackbox_globs=list(s.pi.blackbox_globs),
            mav_source_sysid=s.mavlink.source_sysid,
            mav_source_compid=s.mavlink.source_compid,
            mav_target_sysid=s.mavlink.target_sysid,
            video_active=self._video is not None,
            pinned_hostkey=(ssh.value.get("fingerprint") if ssh else None),
            watchdog_expected_runtime=s.pi.watchdog_expected_runtime,
            blackbox_sleep_s=s.pi.blackbox_sleep_s,
            expected_fc_byid=s.pi.expected_fc_byid,
            video_backend=s.video.backend,
            srt_profile=s.video.srt_profile,
            ping_target_configured=bool(s.pi.ping_target),
            zte_gateway_configured=bool(s.pi.zte_gateway),
            ground_ip_configured=bool(s.pi.ground_ip),
            zte_gateway=s.pi.zte_gateway, ground_ip=s.pi.ground_ip, lte_interface=s.pi.lte_interface,
            mesh_enabled=s.mesh.enabled, mesh_stale_after_s=s.mesh.stale_after_s,
            evaluator="lora_only" if self.lora_only else "desktop",
        )

    # ------------------------------------------------------------------ connect
    def lora_only_problem(self) -> str | None:
        """Why a LoRa-only connection cannot start, or None."""
        m = self.settings.mesh
        if not m.enabled:
            return "קישור LoRa לא מופעל. הגדרות → LoRa: סמן 'הפעל', בחר פורט ושמור מפתח."
        if self.settings.simulation:
            return None
        if not m.port:
            return "לא נבחר פורט למכשיר ה-LoRa. הגדרות → LoRa: בחר את פורט ה-T-Echo."
        if self.mesh_key() is None:
            return ("לא נשמר מפתח משותף ל-LoRa. בלי מפתח החבילות מה-Pi לא מאומתות, ובחיבור LoRa בלבד אין שום נתון אחר. "
                    "הגדרות → LoRa: צור או הזן מפתח.")
        return None

    def connect_lora_only(self) -> None:
        """Connect over the LoRa backup link alone: no SSH, no MAVLink. Works without Pi address settings."""
        if self.connected:
            return
        problem = self.lora_only_problem()
        if problem:
            self.listener.on_notice("error", problem)
            self.listener.on_connection_changed()
            return
        s = self.settings
        self.session = SessionLog()
        self.store = ObservationStore(simulated=s.simulation)
        self.statustext.clear()
        self.video_perf = []
        self._perf_last_t = None
        self.connected = True
        self.lora_only = True
        self.connecting_mode = "simulation" if s.simulation else "live"
        mesh_store = self.store
        if s.simulation:
            # The simulated vehicle feeds only the simulated Pi: this computer sees nothing but LoRa.
            mesh_store = ObservationStore(simulated=True)
            self._sim_air = SimDrone(mesh_store, SessionLog(), s.sim_scenario, s.connection.link_path,
                                     on_text=lambda item: None)
            self._sim_air.start()
        self.session.event("info", "app", "חיבור LoRa בלבד: אין SSH ואין MAVLink. טלמטריה מצומצמת ופקודות דרך x500-mesh.")
        self._start_mesh(sim_source=mesh_store)
        if self._mesh is None:
            self.connected = self.lora_only = False
            if self._sim_air:
                self._sim_air.stop()
                self._sim_air = None
        self.listener.on_connection_changed()

    def upgrade_available(self) -> bool:
        """LoRa-only, and the Pi reports the cellular link up: offer to switch to the full connection."""
        if not (self.connected and self.lora_only):
            return False
        if not self.settings.simulation and (not self.settings.is_configured() or self.auth_problem()):
            return False
        o = self.store.get("mesh.telem")
        if o is None or not isinstance(o.value, dict):
            return False
        if o.age(time.monotonic()) > self.settings.mesh.stale_after_s:
            return False
        return o.value.get("lte") == 2 and bool(o.value.get("tailscale_up"))

    def upgrade_to_full(self) -> None:
        """Explicit user action: start SSH + MAVLink alongside the running LoRa link (same session)."""
        if not (self.connected and self.lora_only):
            return
        s = self.settings
        if not s.simulation:
            problem = ("יש להגדיר כתובת ושם משתמש של ה-Pi בהגדרות לפני חיבור מלא."
                       if not s.is_configured() else self.auth_problem())
            if problem:
                self.listener.on_notice("error", problem)
                return
        self.lora_only = False
        self.session.event("info", "app", "מעבר מחיבור LoRa בלבד לחיבור מלא (SSH + MAVLink). קישור ה-LoRa ממשיך לפעול.")
        if s.simulation:
            self._sim = SimDrone(self.store, self.session, s.sim_scenario, s.connection.link_path,
                                 on_text=self._on_text)
            self._sim.start()
        else:
            self._start_live()
        self.listener.on_connection_changed()

    def connect(self) -> None:
        if self.connected:
            return
        s = self.settings
        self.lora_only = False
        self.session = SessionLog()
        self.store = ObservationStore(simulated=s.simulation)
        self.statustext.clear()
        self.video_perf = []
        self._perf_last_t = None
        self.connected = True
        if s.simulation:
            self.connecting_mode = "simulation"
            self._sim = SimDrone(self.store, self.session, s.sim_scenario, s.connection.link_path,
                                 on_text=self._on_text)
            self._sim.start()
            self._start_mesh()
        else:
            self.connecting_mode = "live"
            if not s.is_configured():
                self.connected = False
                self.listener.on_notice("error", "יש להגדיר כתובת ושם משתמש של ה-Pi בהגדרות לפני החיבור.")
                self.listener.on_connection_changed()
                return
            problem = self.auth_problem()
            if problem:
                self.connected = False
                self.listener.on_notice("error", problem)
                self.listener.on_connection_changed()
                return
            self._start_live()
            self._start_mesh()
        self.listener.on_connection_changed()

    def auth_problem(self) -> str | None:
        """A clear message when the chosen authentication cannot work, checked before connecting."""
        c = self.settings.connection
        if c.auth_method == "key":
            if not c.key_path:
                return ("נבחר אימות 'מפתח SSH' אבל לא נבחר קובץ מפתח. בהגדרות → חיבור: בחר קובץ מפתח, "
                        "או שנה את 'אימות' ל'סיסמה', שמור סיסמה ולחץ 'שמור'.")
            if not Path(c.key_path).is_file():
                return f"קובץ המפתח לא נמצא: \u2066{c.key_path}\u2069"
        if c.auth_method == "password" and not credentials.get(
                credentials.password_id(c.username, c.host, c.ssh_port)):
            return ("נבחר אימות 'סיסמה' אבל לא נשמרה סיסמה לכתובת ולמשתמש האלה. בהגדרות → חיבור: "
                    "'שמור סיסמה / passphrase…', ואז 'שמור'.")
        return None

    def _auth(self) -> SshAuth:
        c = self.settings.connection
        auth = SshAuth(method=c.auth_method, key_path=c.key_path)
        if c.auth_method == "password":
            auth.password = credentials.get(credentials.password_id(c.username, c.host, c.ssh_port))
        elif c.key_path:
            auth.passphrase = credentials.get(credentials.passphrase_id(c.key_path))
        return auth

    def known_hosts(self) -> KnownHosts:
        return KnownHosts(self.settings_store.known_hosts)

    def _start_live(self) -> None:
        s = self.settings
        c = s.connection
        self._ssh = SshManager(
            self.store, self.session, host=c.host, port=c.ssh_port, user=c.username,
            auth_provider=self._auth, known_hosts=self.known_hosts(), connect_timeout=c.connect_timeout_s,
            on_hostkey_unknown=self._on_hostkey_unknown)
        self._ssh.start()
        self._poller = PiPoller(self._ssh, self.store, self.session,
                                settings_provider=lambda: (self.settings.pi, self.settings.video),
                                previous_boot_id=s.last_boot_id, on_boot_id=self._on_boot_id)
        self._poller.start()
        m = s.mavlink
        ingest = MavIngest(self.store, self.session, simulated=False, endpoint=self._mav_endpoint_text(),
                           target_sysid=m.target_sysid, my_sysid=m.source_sysid, my_compid=m.source_compid,
                           on_text=self._on_text)
        cfg = MavConfig(source_sysid=m.source_sysid, source_compid=m.source_compid,
                        request_messages=m.request_messages, request_interval_s=m.request_interval_s)
        self._mav = MavlinkClient(self._mav_stream_factory(), ingest, self.session, cfg,
                                  describe=self._mav_endpoint_text())
        # Read-only PARAM_REQUEST_READ, queued now and sent once the vehicle HEARTBEAT is live,
        # so the checks have parameters without waiting for "run preflight".
        self._mav.refresh(self._param_names())
        self._mav.start()

    # ------------------------------------------------------------------ LoRa (Meshtastic) backup link
    def mesh_key(self) -> bytes | None:
        raw = credentials.get(credentials.mesh_key_id())
        if not raw:
            return None
        try:
            return mesh_proto.parse_key(raw)
        except mesh_proto.ProtoError as e:
            self.listener.on_notice("warning", f"מפתח ה-LoRa השמור אינו תקין: {e}")
            return None

    def _start_mesh(self, sim_source: ObservationStore | None = None) -> None:
        m = self.settings.mesh
        if not m.enabled:
            return
        try:
            dest = mt.parse_node_id(m.dest_node) or mt.BROADCAST
            peer = mt.parse_node_id(m.peer_node)
        except ValueError as e:
            self.listener.on_notice("error", f"LoRa: {e}")
            return

        def save_counter(n: int) -> None:
            self.settings.mesh.last_counter = n
            try:
                self.save_settings()
            except OSError:
                log.warning("could not save the LoRa counter")
        common = dict(counter=mesh_proto.Counter(last=m.last_counter), on_counter=save_counter,
                      on_text=self._on_text, max_telem_age_for_command_s=m.max_telem_age_for_command_s,
                      channel=m.channel, dest=dest, peer=peer)
        if self.simulation:
            key = mesh_proto.new_key()
            store = sim_source or self.store

            if common["dest"] == mt.BROADCAST:
                common["dest"] = 0x51A0002          # the simulated drone T-Echo (shutdown buttons need a node)

            def factory(**cb):
                return SimMeshRadio(store, key, **cb)
            self._mesh = MeshGround(self.store, self.session, key=key, radio_factory=factory,
                                    source="SIM LoRa", **common)
        else:
            key = self.mesh_key()
            if key is None:
                self.listener.on_notice("warning", "LoRa: לא נשמר מפתח משותף (הגדרות → LoRa). "
                                                   "חבילות מה-Pi לא יאומתו ולא יוצגו.")
            port = m.port

            def factory(**cb):
                return mt.MeshRadio(lambda: mt.open_serial(port), **cb)
            self._mesh = MeshGround(self.store, self.session, key=key, radio_factory=factory, **common)
        self._mesh.start()

    def mesh_active(self) -> bool:
        return self._mesh is not None

    def mesh_request_status(self) -> str | None:
        if self._mesh is None:
            return "קישור ה-LoRa לא פעיל (הגדרות → LoRa, ואז התחבר)"
        try:
            self._mesh.request_status()
        except (RuntimeError, ConnectionError) as e:
            return str(e)
        return None

    def mesh_command_ready(self) -> str | None:
        if self._mesh is None:
            return "קישור ה-LoRa לא פעיל"
        if not self.settings.mesh.commands_enabled:
            return "פקודות LoRa מושבתות בהגדרות האפליקציה"
        return self._mesh.command_ready()

    def mesh_command(self, cmd: int, alt_m: float | None = None) -> str | None:
        """Explicit, confirmed user action: send one signed command to x500-mesh on the Pi."""
        why = self.mesh_command_ready()
        if why:
            return why
        try:
            self._mesh.send_command(cmd, alt_m)
        except (RuntimeError, ValueError, ConnectionError) as e:
            return str(e)
        return None

    # T-Echo shutdown (Meshtastic admin; independent of x500-mesh and of the LoRa HMAC key)
    SHUTDOWN_GUARD_S = 300.0

    def mesh_shutdown_ready(self, target: str) -> str | None:
        """target: 'remote' (drone T-Echo), 'local' (laptop T-Echo) or 'both'. None when allowed."""
        if self._mesh is None:
            return "קישור ה-LoRa לא פעיל (התחבר, או 'התחבר ב-LoRa בלבד')"
        if target in ("remote", "both"):
            o = self.store.get("mesh.telem")
            if o is not None and isinstance(o.value, dict) and o.age(time.monotonic()) <= self.SHUTDOWN_GUARD_S:
                t = o.value
                if t.get("armed") or t.get("landed_state") in (2, 3, 4):
                    return ("הטלמטריה האחרונה מראה שהרחפן חמוש או באוויר. "
                            "אסור לכבות את ה-LoRa שלו בזמן טיסה")
        return self._mesh.shutdown_ready("remote" if target == "both" else target)

    def mesh_shutdown(self, target: str) -> str | None:
        """Explicit, confirmed user action. Returns an error text or None."""
        why = self.mesh_shutdown_ready(target)
        if why:
            return why
        targets = {"remote": ("remote",), "local": ("local",), "both": ("remote", "local")}[target]
        try:
            self._mesh.shutdown(targets)
        except (RuntimeError, ValueError, ConnectionError) as e:
            return str(e)
        return None

    def _param_names(self) -> list[str]:
        extra = []
        for group in (self.profile.expected_params or {}).values():
            extra.extend(group.keys())
        return all_params(extra)

    def _mav_endpoint_text(self) -> str:
        m = self.settings.mavlink
        if m.transport == "tcp":
            return f"tcp:{m.tcp_host}:{m.tcp_port}"
        if m.transport == "udp_listen":
            return f"udp-listen:{m.udp_port}"
        return f"ssh:{self.settings.connection.host} → {m.tunnel_host}:{m.tunnel_port}"

    def _mav_stream_factory(self):
        m = self.settings.mavlink
        if m.transport == "tcp":
            return lambda: TcpStream(m.tcp_host or self.settings.connection.host, m.tcp_port)
        if m.transport == "udp_listen":
            udp = {"ip": m.udp_allowed_peer, "stream": None}

            def udp_factory():
                # Keep the first sender's address across reconnects, so a reconnect is not a new race.
                if udp["stream"] is not None and udp["stream"].allowed_ip:
                    udp["ip"] = udp["stream"].allowed_ip
                udp["stream"] = UdpListenStream(m.udp_port, allowed_peer=udp["ip"])
                return udp["stream"]
            return udp_factory.stream
            return udp_factory

        def factory():
            ssh = self._ssh.wait_session(timeout=5.0)
            return SshChannelStream(ssh, m.tunnel_host, m.tunnel_port)
        return factory

    def _on_boot_id(self, boot_id: str) -> None:
        self.settings.last_boot_id = boot_id
        try:
            self.save_settings()
        except OSError:
            pass

    def _on_hostkey_unknown(self, e: HostKeyUnknown) -> None:
        self._pending_hostkey = e
        self.listener.on_hostkey_unknown({"host": e.host, "port": e.port, "key_type": e.key_type,
                                          "fingerprint": e.fingerprint})

    def trust_pending_host_key(self) -> None:
        e = self._pending_hostkey
        if e is None:
            return
        self.known_hosts().add(e.host, e.port, e.key)
        self._pending_hostkey = None
        self.session.event("info", "ssh", f"מפתח השרת אושר ונשמר: {e.key_type} {e.fingerprint}")
        if self._ssh:
            self._ssh.stop()
            self._ssh.start()

    def reject_pending_host_key(self) -> None:
        self._pending_hostkey = None
        self.disconnect()

    def forget_host_key(self) -> bool:
        c = self.settings.connection
        return self.known_hosts().forget(c.host, c.ssh_port)

    def disconnect(self) -> threading.Thread | None:
        """Returns the background teardown thread (None when not connected)."""
        if not self.connected:
            return None
        # Stop video while still connected: stopping the Pi service this app started needs the
        # disarmed check and the SSH session, both of which go away below.
        video_stop = self.stop_video()
        self.connected = False
        workers = [w for w in (self._mesh, self._sim, self._sim_air, self._mav, self._poller, self._ssh)
                   if w is not None]
        self._sim = self._sim_air = self._mav = self._poller = self._ssh = self._mesh = None
        self.lora_only = False

        def _stop_all():
            if video_stop is not None:
                video_stop.join(20.0)
            for w in workers:
                try:
                    w.stop()
                except Exception:  # noqa: BLE001
                    log.exception("stop failed")
        t = threading.Thread(target=_stop_all, name="disconnect", daemon=True)
        t.start()
        self.session.event("info", "app", "נותק לבקשת המשתמש")
        self.listener.on_connection_changed()
        return t

    def shutdown(self, timeout: float = 15.0) -> None:
        """App exit: wait (bounded) for the teardown, so a Pi service this app started is stopped."""
        t = self.disconnect()
        if t is not None:
            t.join(timeout)

    # ------------------------------------------------------------------ preflight
    def run_preflight(self) -> None:
        self.session.new_preflight()
        self.manual.reset()
        self.preflight_started = time.time()
        self.session.event("info", "app", "התחיל סשן בדיקה חדש - הרשימה הידנית אופסה")
        if self._sim:
            self._sim.request_refresh(prearm_diagnostic=self.settings.mavlink.prearm_diagnostic)
        if self._poller:
            self._poller.refresh()
        if self._mav:
            self._mav.refresh(self._param_names())
            if self.settings.mavlink.prearm_diagnostic:
                self._mav.request_prearm_diagnostic()
        if self.lora_only and self._mesh is not None:
            self.mesh_request_status()

    def preflight_progress(self) -> dict:
        """What has been refreshed since 'run preflight' was pressed."""
        if self.preflight_started is None:
            return {}
        out = {}
        col = self.store.get("pi.collector")
        out["pi"] = bool(col and col.t_wall >= self.preflight_started)
        if self._mav:
            out["params_pending"] = self._mav.pending_params()
        elif self._sim:
            out["params_pending"] = 0
        return out

    def _sample_video_performance(self) -> None:
        """While video plays, pair each new Pi sample (CPU/temp/processes) with the measured FPS."""
        w = self._video
        col = self.store.get("pi.collector")
        if w is None or col is None or col.t_mono == self._perf_last_t or w.state != "playing":
            return
        self._perf_last_t = col.t_mono
        try:
            sec = col.value["sections"]
            cpu = sec["cpu"]["data"] or {}
            temp = (sec["thermal"]["data"] or {}).get("cpu_temp_c")
        except (KeyError, TypeError):
            return
        st = w.status()
        v = self.settings.video
        self.video_perf.append({
            "t": time.strftime("%H:%M:%S"),
            "requested": self._video_profile_text(),
            "decoded": f"{st.get('width')}x{st.get('height')}",
            "fps_measured": st.get("fps"),
            "pi_cpu_total_pct": cpu.get("usage_pct"),
            "pi_temp_c": temp,
            "camera_processes": [p for p in cpu.get("processes") or []
                                 if not str(p.get("name", "")).startswith("mavlink")],
        })
        if len(self.video_perf) > 720:
            del self.video_perf[:360]

    def video_perf_summary(self) -> dict | None:
        rows = self.video_perf
        if not rows:
            return None

        def stats(key):
            vals = [r[key] for r in rows if isinstance(r.get(key), (int, float))]
            return None if not vals else {"min": min(vals), "avg": round(sum(vals) / len(vals), 1), "max": max(vals)}
        cam = [sum(p.get("cpu_pct_of_one_core") or 0 for p in r["camera_processes"]) for r in rows]
        return {
            "samples": len(rows),
            "requested": rows[-1]["requested"],
            "fps_measured": stats("fps_measured"),
            "pi_cpu_total_pct": stats("pi_cpu_total_pct"),
            "pi_temp_c": stats("pi_temp_c"),
            "camera_processes_cpu_pct_of_one_core": None if not cam else
            {"min": min(cam), "avg": round(sum(cam) / len(cam), 1), "max": max(cam)},
            "note": "דגימות CPU של חצי שנייה כל מחזור איסוף; אינן מודדות השהיה (latency).",
            "rows": rows[-60:],
        }

    def evaluate(self):
        self._sample_video_performance()
        w = self._video
        if w is not None and w.state != "stopped":
            # The worker reports only state changes; the frame age and FPS move on every frame.
            self._on_video_status(w.status(), notify=False)
        ctx = Ctx(self.store.snapshot(), self.profile, self.drone_config(), self.session)
        results = evaluate(ctx)
        return results, aggregate(results), ctx.snap

    # ------------------------------------------------------------------ telemetry helpers
    def _on_text(self, item: dict) -> None:
        self.statustext.append(item)
        self.listener.on_statustext(item)

    def vehicle_armed(self) -> tuple[bool | None, str]:
        o = self.store.get("mav.msg.HEARTBEAT")
        if o is None:
            return None, "לא התקבל HEARTBEAT מבקר הטיסה"
        age = time.monotonic() - o.t_mono
        if age > 3.0:
            return None, f"ה-HEARTBEAT האחרון ישן ({age:.0f}s)"
        armed = P.is_armed(o.value)
        if armed is None:
            return None, "שדה base_mode לא תקין"
        return armed, ""

    def camera_gate(self) -> CameraGate:
        if not self.connected:
            return CameraGate(False, "יש להתחבר קודם")
        if self.lora_only:
            return CameraGate(False, "בחיבור LoRa בלבד אין וידאו (רוחב הפס של LoRa כ-1 kbps).")
        armed, why = self.vehicle_armed()
        if armed is None:
            return CameraGate(False, f"לא ניתן לאשר שהרחפן אינו חמוש ({why}). הפעלת מצלמה מותרת רק כשהוא לא חמוש.")
        if armed:
            return CameraGate(False, "הרחפן חמוש. הפעלה או שינוי הגדרות מצלמה מותרים רק כשהוא לא חמוש.")
        return CameraGate(True, "")

    # ------------------------------------------------------------------ mavlink-router
    ROUTER_STATE_MAX_AGE_S = 20.0

    def router_gate(self) -> CameraGate:
        """The router restart is offered only when fresh Pi data shows systemd has it down."""
        if not self.connected or self.simulation or self._ssh is None:
            return CameraGate(False, "יש להתחבר ל-Pi אמיתי")
        if self._router_busy:
            return CameraGate(False, "הפעלה מחדש כבר מתבצעת")
        col = self.store.get("pi.collector")
        if col is None or col.age(time.monotonic()) > self.ROUTER_STATE_MAX_AGE_S:
            return CameraGate(False, "אין נתונים עדכניים מה-Pi על מצב mavlink-router")
        unit = self.settings.pi.services.get("mavlink_router") or "mavlink-router"
        try:
            st = col.value["sections"]["services"]["data"]["units"].get(unit)
        except (KeyError, TypeError, AttributeError):
            st = None
        if not is_down(st):
            return CameraGate(False, "mavlink-router לא מדווח כנפול")
        return CameraGate(True, f"mavlink-router {st.get('ActiveState')}/{st.get('SubState')}")

    def restart_mavlink_router(self) -> CameraGate:
        """Explicit user action (after a confirmation dialog). Runs in the background."""
        gate = self.router_gate()
        if not gate.allowed:
            return gate
        self._router_busy = True
        ssh_mgr = self._ssh

        def work():
            try:
                ssh = ssh_mgr.wait_session(5.0)
                if ssh is None:
                    raise SshError("SSH not connected")
                res = RouterControl(ssh).start_if_down()  # re-reads the state before sending anything
            except Exception as e:  # noqa: BLE001
                self.listener.on_notice("warning", f"הפעלת mavlink-router מחדש נכשלה: {type(e).__name__}: {e}")
                return
            finally:
                self._router_busy = False
            for cmd in res.commands:
                self.session.event("info", "pi", f"פקודה מפורשת ב-Pi: {cmd}")
            if res.ok:
                self.session.event("info", "pi", "mavlink-router הופעל מחדש (פעולה מפורשת)")
                self.listener.on_notice("info", res.message)
                if self._poller:
                    self._poller.refresh()
            else:
                self.session.event("warning", "pi", f"הפעלת mavlink-router נכשלה: {res.message}")
                self.listener.on_notice("warning", router_password_help() if res.needs_password else res.message)
        threading.Thread(target=work, name="router-start", daemon=True).start()
        return gate

    # ------------------------------------------------------------------ video
    def video_running(self) -> bool:
        return self._video is not None

    def start_video(self) -> CameraGate:
        """Explicit user action. Requires a fresh, verified disarmed state."""
        gate = self.camera_gate()
        if not gate.allowed or self._video is not None:
            return gate
        with self._video_lock:
            return self._start_video_locked(gate)

    def _start_video_locked(self, gate: CameraGate) -> CameraGate:
        v = self.settings.video
        common = dict(on_status=self._on_video_status, on_frame=self.listener.on_video_frame,
                      stale_after_s=v.stale_after_s)
        if self.simulation:
            if v.backend == "srt":
                prof = v.profile()
                self._video = SimVideoWorker(prof["width"], prof["height"], prof["fps"], **common)
                if self._sim:
                    self._sim.video_profile = v.srt_profile
            else:
                self._video = SimVideoWorker(v.width, v.height, v.fps, **common)
            self._video.start()
            return gate
        if v.backend == "srt":
            prof = v.profile()
            worker = FfmpegWorker(self._srt_source, width=prof["width"], height=prof["height"],
                                  ffmpeg_path=v.ffmpeg_path, open_timeout_s=v.open_timeout_s,
                                  max_reconnects=v.max_reconnects, on_link=self._on_video_link, **common)
            self._video = worker

            def _prepare_and_start():
                if v.manage_pi_service and not self._ensure_pi_video_service(v.srt_profile, worker):
                    with self._video_lock:
                        if self._video is not worker:
                            return
                        self._video = None
                    self._on_video_status({**worker.status(), "state": "failed",
                                           "error": "שירות הווידאו ב-Pi לא הופעל"})
                    return
                with self._video_lock:
                    if self._video is worker:
                        worker.start()
            self._video_start_thread = threading.Thread(target=_prepare_and_start, name="video-start", daemon=True)
            self._video_start_thread.start()
            return gate
        worker = FfmpegWorker(self._rtsp_source, width=v.width, height=v.height, ffmpeg_path=v.ffmpeg_path,
                              open_timeout_s=v.open_timeout_s, max_reconnects=v.max_reconnects,
                              on_link=self._on_video_link, **common)
        self._video = worker

        def _prepare_and_start_rtsp():
            if v.apply_camera_settings:
                self._configure_camera()
            with self._video_lock:
                if self._video is worker:
                    worker.start()
        self._video_start_thread = threading.Thread(target=_prepare_and_start_rtsp, name="video-start", daemon=True)
        self._video_start_thread.start()
        return gate

    # -- SRT (existing Pi pipeline) -------------------------------------
    def pi_tailscale_ipv4(self) -> str | None:
        col = self.store.get("pi.collector")
        if col is None or not isinstance(col.value, dict):
            return None
        secs = col.value.get("sections") or {}
        ts = (((secs.get("net_probes") or {}).get("data") or {}).get("tailscale") or {})
        if ts.get("ipv4"):
            return ts["ipv4"]
        ips = ((((secs.get("network") or {}).get("data") or {}).get("tailscale") or {}).get("self_ips") or [])
        return next((ip for ip in ips if isinstance(ip, str) and ip.count(".") == 3), None)

    def _srt_source(self):
        v = self.settings.video
        host = v.srt_host.strip() or self.pi_tailscale_ipv4()
        if not host:
            raise RuntimeError("כתובת ה-Tailscale של ה-Pi לא ידועה עדיין (ממתין לנתוני ה-Pi) ולא הוגדרה כתובת SRT")
        return srt_source(host, v.srt_port, v.profile()["latency_us"], extra=v.srt_extra_params)

    def _video_log(self, action: str, profile: str, ok: bool, message: str = "") -> None:
        self.video_service_log.append({"t_wall": time.time(), "action": action, "profile": profile, "ok": ok,
                                       "message": message[:300]})
        del self.video_service_log[:-50]

    def _ensure_pi_video_service(self, profile: str, worker) -> bool:
        """Start x500-video@<profile> if needed (allowlisted sudo -n systemctl). True when it runs."""
        try:
            ssh = self._ssh.wait_session(5.0) if self._ssh else None
            if ssh is None:
                raise SshError("SSH not connected")
            ctl = PiVideoControl(ssh, self.settings.video.unit_template)
            states = ctl.states()
        except Exception as e:  # noqa: BLE001
            msg = f"לא ניתן לקרוא את מצב שירות הווידאו ב-Pi: {type(e).__name__}: {e}"
            self.listener.on_notice("warning", msg)
            self._video_log("state", profile, False, msg)
            return False
        if ctl.is_running(states.get(profile, {})):
            self._video_log("state", profile, True, "already running")
            return True
        gate = self.camera_gate()  # re-check right before changing anything on the Pi
        if not gate.allowed:
            self.listener.on_notice("warning", gate.reason)
            return False
        for other, st in states.items():
            if other != profile and ctl.is_running(st):
                res = ctl.stop(other)
                self._video_log("stop", other, res.ok, res.message)
                if not res.ok:
                    self.listener.on_notice("warning", password_help(profile) if res.needs_password else
                                            f"פרופיל וידאו אחר ({other}) פועל ב-Pi ולא נעצר: {res.message}")
                    return False
                self.session.event("info", "video", f"שירות הווידאו {other} נעצר ב-Pi (החלפת פרופיל)")
        res = ctl.start(profile)
        self._video_log("start", profile, res.ok, res.message)
        if not res.ok:
            self.listener.on_notice("warning", password_help(profile) if res.needs_password else
                                    f"הפעלת שירות הווידאו ב-Pi נכשלה: {res.message}")
            self.session.event("warning", "video", f"הפעלת x500-video@{profile} נכשלה: {res.message}")
            return False
        self.session.event("info", "video", f"שירות הווידאו x500-video@{profile} הופעל ב-Pi (פעולה מפורשת)")
        with self._video_lock:
            still_wanted = self._video is worker
            if still_wanted:
                self._video_service_started = profile
        if not still_wanted:
            # "stop video" was pressed while the service was starting: undo what this app started.
            gate, ssh_mgr = getattr(worker, "stop_ctx", None) or (self.camera_gate(), self._ssh)
            if self.settings.video.stop_pi_service_on_stop:
                self._stop_pi_video_service(profile, gate, ssh_mgr)
            return False
        deadline = time.monotonic() + max(1.0, self.settings.video.service_start_wait_s)
        while time.monotonic() < deadline:
            try:
                if ctl.is_running(ctl.state(profile)):
                    time.sleep(0.8)  # the listener binds right after the unit becomes active
                    return True
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.4)
        self.listener.on_notice("warning", f"x500-video@{profile} לא הגיע למצב פעיל. בדוק את יומן השירות ב-Pi.")
        return False

    def _stop_pi_video_service(self, profile: str, gate: CameraGate, ssh_mgr: SshManager | None) -> None:
        """gate and ssh_mgr are taken when the stop was requested (a disconnect tears both down)."""
        if not gate.allowed:
            self.listener.on_notice("warning", "הצפייה נעצרה במחשב, אבל שירות הווידאו ב-Pi נשאר פועל: " + gate.reason)
            self._video_log("stop", profile, False, "not stopped: " + gate.reason)
            return
        try:
            ssh = ssh_mgr.wait_session(5.0) if ssh_mgr else None
            if ssh is None:
                raise SshError("SSH not connected")
            res = PiVideoControl(ssh, self.settings.video.unit_template).stop(profile)
        except Exception as e:  # noqa: BLE001
            self.listener.on_notice("warning", f"עצירת שירות הווידאו ב-Pi נכשלה: {type(e).__name__}: {e}")
            return
        self._video_log("stop", profile, res.ok, res.message)
        if res.ok:
            self.session.event("info", "video", f"שירות הווידאו x500-video@{profile} נעצר ב-Pi")
        else:
            self.listener.on_notice("warning", password_help(profile) if res.needs_password else
                                    f"עצירת שירות הווידאו ב-Pi נכשלה: {res.message}")

    # -- RTSP / MediaMTX alternative -------------------------------------
    def _rtsp_source(self):
        v = self.settings.video
        return rtsp_source(self._video_url(), "tcp" if v.transport == "ssh_tunnel" else v.rtsp_transport)

    def _video_url(self) -> str:
        v = self.settings.video
        if v.direct_url:
            return v.direct_url
        if v.transport == "ssh_tunnel":
            with self._video_lock:  # called from the worker thread; never outlive stop_video()
                if self._video is None:
                    raise RuntimeError("video stopped")
                if self._forwarder is None:
                    ssh_mgr = self._ssh
                    if ssh_mgr is None:
                        raise SshError("SSH not running")
                    fw = LocalForwarder(lambda: ssh_mgr.wait_session(5.0), "127.0.0.1", v.rtsp_port)
                    fw.start()
                    self._forwarder = fw
                return f"rtsp://127.0.0.1:{self._forwarder.port}/{v.path}"
        return f"rtsp://{self.settings.connection.host}:{v.rtsp_port}/{v.path}"

    def _configure_camera(self) -> None:
        """Explicit camera reconfiguration (runtime MediaMTX path config) - disarmed only."""
        import json
        import shlex

        from .pi_side import script_source

        gate = self.camera_gate()
        if not gate.allowed:
            self.listener.on_notice("warning", gate.reason)
            return
        v = self.settings.video
        try:
            ssh = self._ssh.wait_session(5.0)
            cmd = (f"{shlex.quote(self.settings.pi.python)} -I - configure --api {shlex.quote(v.mediamtx_api)} "
                   f"--path {shlex.quote(v.path)} --width {int(v.width)} --height {int(v.height)} "
                   f"--fps {float(v.fps)} --bitrate {int(v.bitrate_kbps) * 1000}")
            res = ssh.exec(cmd, stdin=script_source("x500fs_camera.py"), timeout=15)
            info = json.loads(res.stdout.decode("utf-8", "replace") or "{}")
        except Exception as e:  # noqa: BLE001
            info = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        self.camera_info = info
        if info.get("ok"):
            changed = info.get("changed") or {}
            self.session.event("info", "camera", "הגדרות מצלמה: " + (str(changed) if changed else "ללא שינוי"))
        else:
            self.listener.on_notice("warning", f"לא ניתן להחיל הגדרות מצלמה: {info.get('error')}")
            self.session.event("warning", "camera", f"הגדרת מצלמה נכשלה: {info.get('error')}")

    def _on_video_link(self, up: bool, reason: str) -> None:
        if up:
            self.session.link_up("video")
        else:
            self.session.link_down("video", reason)

    def _on_video_status(self, st: dict, notify: bool = True) -> None:
        try:
            self.store.put("video.state", st, "video", simulated=self.store.simulated)
        except Exception:  # noqa: BLE001
            pass
        if notify:
            self.listener.on_video_status(st)

    def stop_video(self) -> threading.Thread | None:
        """Returns the background stop thread (None when no video was running)."""
        v = self.settings.video
        may_stop_service = not self.simulation and v.manage_pi_service and v.stop_pi_service_on_stop
        with self._video_lock:
            w = self._video
            self._video = None
            started, self._video_service_started = self._video_service_started, None
            fw, self._forwarder = self._forwarder, None
            start_t, self._video_start_thread = self._video_start_thread, None
            if w is not None and may_stop_service:
                # Disarmed check and SSH as of this request: a start still in flight uses them to undo itself.
                w.stop_ctx = (self.camera_gate(), self._ssh)
        if fw:
            fw.stop()
        if w is None:
            return None
        try:
            self.store.put("video.state", {"state": "stopped"}, "video", simulated=self.store.simulated)
        except Exception:  # noqa: BLE001
            pass
        self.session.link_up("video")  # an explicit stop is not an interruption
        if self._sim:
            self._sim.video_profile = None

        def _stop():
            if start_t is not None and start_t is not threading.current_thread():
                start_t.join(v.service_start_wait_s + 30)
            w.stop()
            if started and may_stop_service:
                self._stop_pi_video_service(started, *w.stop_ctx)
        t = threading.Thread(target=_stop, name="video-stop", daemon=True)
        t.start()
        return t

    def video_worker(self):
        return self._video

    # ------------------------------------------------------------------ report
    def settings_summary(self) -> dict[str, Any]:
        s = self.settings
        return {
            "mode": "simulation" if self.simulation else "live",
            "drone": s.drone_name,
            "host": s.connection.host if not self.simulation else "SIM",
            "ssh_user": s.connection.username if not self.simulation else "SIM",
            "auth_method": s.connection.auth_method,
            "link_path": s.connection.link_path,
            "mavlink_transport": s.mavlink.transport,
            "mavlink_endpoint": self._mav_endpoint_text() if not self.simulation else "SIM",
            "mavlink_requests_enabled": s.mavlink.request_messages,
            "app_sysid": s.mavlink.source_sysid,
            "video_backend": s.video.backend,
            "video_transport": "srt (caller)" if s.video.backend == "srt" else f"rtsp ({s.video.transport})",
            "video_profile": self._video_profile_text(),
            "video_manage_pi_service": s.video.manage_pi_service,
            "lora_enabled": s.mesh.enabled,
            "lora_commands_enabled": s.mesh.commands_enabled,
            "lora_only": self.lora_only,
        }

    def _video_profile_text(self) -> str:
        v = self.settings.video
        if v.backend == "srt":
            p = v.profile()
            return (f"{v.srt_profile}: {p['width']}x{p['height']}@{p['fps']} {p['bitrate_kbps']}kbps, "
                    f"SRT latency {p['latency_us'] // 1000}ms (requested, not measured)")
        return f"{v.width}x{v.height}@{v.fps}"

    # ------------------------------------------------------------------ local config import
    def plan_local_config(self, path) -> Any:
        """Preview of importing a local settings file (nothing is written yet)."""
        from . import local_config

        return local_config.plan(local_config.read(path), self.settings, self.settings_store.profiles_dir)

    def apply_local_config(self, plan) -> None:
        """Explicit user action after reviewing the preview. Only allowed while disconnected."""
        from . import local_config

        if self.connected:
            raise RuntimeError("יש להתנתק לפני ייבוא הגדרות")
        local_config.apply(plan, self.settings_store)
        self.settings = self.settings_store.load()
        self.store = ObservationStore(simulated=self.settings.simulation)
        self.load_profile()
        self.session.event("info", "app", "הגדרות מקומיות יובאו מקובץ (" + str(len(plan.changes)) + " שינויים)")

    def export_diagnostics(self, directory: Path | None = None, journal_lines: int = 40) -> Path:
        """Explicit user action: read-only Pi diagnostics + collector + session log, redacted, saved locally."""
        from . import diagnostics

        pi_diag, err = None, None
        if self.simulation:
            err = "simulation mode - no Pi diagnostics"
        else:
            try:
                ssh = self._ssh.wait_session(5.0) if self._ssh else None
                if ssh is None:
                    raise SshError("SSH not connected")
                pi_diag = diagnostics.run_pi_diag(ssh, self.settings.pi.python, journal_lines)
            except Exception as e:  # noqa: BLE001
                err = f"{type(e).__name__}: {e}"
        col = self.store.get("pi.collector")
        secrets = []
        c = self.settings.connection
        for ident in (credentials.password_id(c.username, c.host, c.ssh_port),
                      credentials.passphrase_id(c.key_path) if c.key_path else None):
            if ident and not self.simulation:
                val = credentials.get(ident)
                if val:
                    secrets.append(val)
        doc = diagnostics.build_bundle(
            pi_diag, err, col.value if col else None, [e.to_dict() for e in self.session.events()],
            [i.to_dict() for i in self.session.interruptions()], self.settings_summary(), self.simulation,
            extra_secrets=secrets + [c.username, c.host] if not self.simulation else secrets,
            private=self.settings.report_hide_private)
        path = diagnostics.save_bundle(doc, directory or self.settings.reports_path())
        self.session.event("info", "app", f"ייצוא אבחון נשמר: {path.name}")
        return path

    def export_report(self, directory: Path | None = None) -> tuple[Path, Path]:
        results, overall, snap = self.evaluate()
        secrets = []
        c = self.settings.connection
        for ident in (credentials.password_id(c.username, c.host, c.ssh_port),
                      credentials.passphrase_id(c.key_path) if c.key_path else None):
            if ident and not self.simulation:
                val = credentials.get(ident)
                if val:
                    secrets.append(val)
        from .video.ffmpeg_tools import describe as ffmpeg_describe
        video = {"current": self._video.status() if self._video else None,
                 "camera_settings_applied": self.camera_info,
                 "pi_service_actions": list(self.video_service_log),
                 "decoder": ffmpeg_describe(self.settings.video.ffmpeg_path) if not self.simulation else "SIM",
                 "performance": self.video_perf_summary()}
        doc = build_report(
            snap=snap, results=results, overall=overall, profile_summary=self.profile.summary(),
            profile_error=self.profile_error, settings_summary=self.settings_summary(),
            manual=self.manual.to_list(), manual_done=self.manual.done_count(), manual_total=self.manual.total(),
            interruptions=[i.to_dict() for i in self.session.interruptions()],
            events=[e.to_dict() for e in self.session.events()], statustext=list(self.statustext),
            video=video, session_id=self.session.session_id, preflight_started=self.preflight_started,
            extra_secrets=secrets, private=self.settings.report_hide_private,
        )
        return save_report(doc, directory or self.settings.reports_path())
