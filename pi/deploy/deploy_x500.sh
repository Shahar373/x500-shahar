#!/bin/bash
# Explicit deployment of the corrected X500 scripts and the shared x500fs library.
#
#   sudo bash deploy_x500.sh            # DRY RUN: shows what would change (diffs), changes nothing
#   sudo bash deploy_x500.sh --apply    # backs up every replaced file, then installs
#
# Run it from an unpacked bundle (python tools/make_pi_bundle.py) or from a checkout of the repo.
# The desktop app never runs this. Nothing is restarted automatically; the script prints the
# explicit commands. x500-video-run (Pi camera or USB webcam) is replaced; the x500-video command,
# x500-video@.service, /etc/x500/video.conf, mavlink-router and the watchdog configuration are NOT touched.
set -euo pipefail

APPLY=0
[ "${1:-}" = "--apply" ] && APPLY=1
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -d "$HERE/x500/bin" ]; then PI_SRC="$HERE/x500"; LIB_SRC="$HERE/lib"          # bundle layout
else PI_SRC="$HERE/../x500"; LIB_SRC="$HERE/../../src"; fi                       # repo layout
[ -d "$PI_SRC/bin" ] && [ -d "$LIB_SRC/x500fs" ] || { echo "cannot find x500/bin and x500fs sources" >&2; exit 1; }

# X500FS_DEPLOY_ROOT: install under another root (used by the automated tests). Empty = real system.
R="${X500FS_DEPLOY_ROOT:-}"
CONF="$R/etc/x500/x500.conf"
LIB_DST="$R/opt/x500fs/lib"
STAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP="$R/var/backups/x500fs/$STAMP"
OWN=(-o root -g root)

if [ -n "$R" ]; then
    OWN=()
elif [ "$APPLY" = 1 ] && [ "$(id -u)" -ne 0 ]; then   # the dry run only reads, so it may run unprivileged
    echo "Run with sudo (installs into /usr/local/bin, /opt and /etc)." >&2; exit 1
fi
[ "$APPLY" = 1 ] && echo "== APPLY mode ==" || echo "== DRY RUN (nothing will be changed; add --apply to install) =="

# ---------------------------------------------------------------- configuration
if [ ! -f "$CONF" ]; then
    echo
    echo "No $CONF yet."
    if [ "$APPLY" = 1 ]; then
        install -D -m 0644 "${OWN[@]}" "$PI_SRC/etc/x500/x500.conf.example" "$CONF"
        echo "Installed the example to $CONF. Edit it (GROUND_IP, ZTE_GATEWAY, X500_VENV_PYTHON, ...),"
        echo "then run this script again with --apply."
    else
        echo "With --apply the example would be copied there first; you then edit it and run again."
    fi
    exit 0
fi
if grep -nE '^[^#]*(NOT_CONFIGURED|PI_USER)' "$CONF"; then
    echo "Refusing: $CONF still contains reference markers from the source snapshot (lines above)." >&2
    exit 1
fi
read -r owner mode < <(stat -c '%U %a' "$CONF")
[ -n "$R" ] && owner=root
if [ "$owner" != "root" ] || [ $(( 8#$mode & 8#022 )) -ne 0 ]; then
    echo "Refusing: $CONF must be owned by root and not group/world-writable (it is sourced by root services)." >&2
    echo "Fix: sudo chown root:root $CONF && sudo chmod 644 $CONF" >&2
    exit 1
fi

# ---------------------------------------------------------------- plan
declare -a PLAN=()
add() { PLAN+=("$1|$2|$3"); }   # src|dst|mode
for f in x500-preflight x500-health x500-net x500-blackbox-status x500-diag x500-fc-detect x500-status x500-mesh; do
    add "$PI_SRC/bin/$f" "$R/usr/local/bin/$f" 0755
done
for f in x500-blackbox x500-net-monitor x500-status x500-video-run; do
    add "$PI_SRC/bin/$f" "$R/opt/x500/bin/$f" 0755
done
# New unit (installed, never enabled or started by this script).
add "$PI_SRC/etc/systemd/system/x500-mesh.service" "$R/etc/systemd/system/x500-mesh.service" 0644
LIB_FILES=(x500fs/__init__.py x500fs/pi_side/__init__.py x500fs/pi_side/x500fs_collector.py
           x500fs/pi_side/x500fs_diag.py x500fs/transport/__init__.py x500fs/transport/mav_ingest.py
           x500fs/transport/mavlink_client.py x500fs/transport/streams.py
           x500fs/transport/meshtastic.py)
while IFS= read -r rel; do LIB_FILES+=("$rel"); done < <(cd "$LIB_SRC" && find x500fs/core x500fs/pi_tools \
    -name '*.py' -not -path '*/__pycache__/*' | sort; cd "$LIB_SRC" && ls x500fs/profiles/*.json; \
    [ ! -f x500fs/profiles/__init__.py ] || echo x500fs/profiles/__init__.py)
for rel in "${LIB_FILES[@]}"; do
    [ -f "$LIB_SRC/$rel" ] || { echo "missing library file: $rel" >&2; exit 1; }
    add "$LIB_SRC/$rel" "$LIB_DST/$rel" 0644
done

changed=0
echo
for item in "${PLAN[@]}"; do
    IFS='|' read -r src dst mode <<<"$item"
    if [ ! -e "$dst" ]; then
        echo "NEW      $dst"
        changed=$((changed + 1))
    elif ! cmp -s "$src" "$dst"; then
        echo "REPLACE  $dst  (backup -> $BACKUP${dst#"$R"})"
        case "$dst" in */usr/local/bin/*|*/opt/x500/bin/*) diff -u "$dst" "$src" | head -40 || true; echo "  ...";; esac
        changed=$((changed + 1))
    fi
done
echo
echo "$changed file(s) would change."
if [ "$APPLY" != 1 ]; then
    echo "Dry run only. Review the diffs above, then: sudo bash $0 --apply"
    exit 0
fi

# ---------------------------------------------------------------- apply
for item in "${PLAN[@]}"; do
    IFS='|' read -r src dst mode <<<"$item"
    if [ -e "$dst" ] && ! cmp -s "$src" "$dst"; then
        bak="$BACKUP${dst#"$R"}"   # path relative to the install root, so rollback is cp -a $BACKUP/. $R/
        install -D -m 0644 "$dst" "$bak"
        chmod --reference="$dst" "$bak"
    fi
    if [ ! -e "$dst" ] || ! cmp -s "$src" "$dst"; then
        install -D -m "$mode" "${OWN[@]}" "$src" "$dst"
    fi
done
echo "Installed. Backups (if any): $BACKUP"
echo
echo "Nothing was restarted. The black-box logger and network monitor keep running the OLD"
echo "scripts until you restart them explicitly (do this on the bench, not during a flight):"
echo "  sudo systemctl restart x500-blackbox x500-net-monitor"
echo
echo "A running x500-video@<profile> keeps the OLD x500-video-run until it is stopped and started again"
echo "(x500-video stop ; x500-video degraded). Camera choice: CAMERA= in /etc/x500/video.conf (default auto)."
echo
echo "Try:  x500-health ; x500-blackbox-status ; x500-preflight bench"
echo
echo "LoRa backup link (optional, docs/mesh.md): set MESH_* in $CONF, then"
echo "  sudo x500-mesh --set-key   (paste the key from the desktop app) ; sudo x500-mesh --check"
echo "  sudo systemctl daemon-reload && sudo systemctl enable --now x500-mesh"
echo "Rollback: sudo cp -a $BACKUP/. $R/   (then restart the services above)"
