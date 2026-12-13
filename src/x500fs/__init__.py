"""X500 Flight Station - preflight checks, monitoring and live video.

The app's MAVLink client never sends arm/disarm/mode/motor commands, never
writes parameters and never transmits HEARTBEAT (docs/mavlink-safety.md). The
only exception is the optional LoRa backup link: explicitly enabled, confirmed,
signed commands executed by ``x500-mesh`` on the Pi from a closed list
(docs/mesh.md).
"""

__version__ = "0.1.0"

APP_NAME = "X500 Flight Station"
APP_ID = "X500FlightStation"
