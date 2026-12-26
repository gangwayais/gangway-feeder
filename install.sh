#!/usr/bin/env bash
# Gangway AIS feeder: installer for Raspberry Pi OS and other systemd Linux systems.
#
#   curl -fsSL https://raw.githubusercontent.com/gangwayais/gangway-feeder/main/install.sh | sudo bash
#
# It asks for your station key (get yours on https://gangwayais.com/stations/feed-us/),
# installs the feeder as a system service and starts it. Run it again at any time to
# update the program; your settings are kept unless you give new ones.
#
# Options:
#   --key KEY          station key (otherwise GANGWAY_KEY, the existing settings, or a prompt)
#   --udp PORT         UDP port (or host:port) to listen on; default 10110. "off" to disable
#   --tcp HOST:PORT    also read NMEA from a TCP server (AIS-catcher, rtl_ais, Signal K, kplex)
#   --serial DEVICE    also read a serial receiver, for example /dev/ttyACM0 (dAISy)
#   --baud N           serial speed, default 38400
#   --send-own         also send your own vessel (VDO); by default it stays on board
#   --status           show whether the service runs, and its last log lines
#   --uninstall        remove the feeder, its settings and its service user
#   --help
#
# Copyright (c) 2026 Gangway AIS. MIT licence.

set -eu

FEED_US="https://gangwayais.com/stations/feed-us/"
SOURCE_URL="${GF_SOURCE_URL:-https://raw.githubusercontent.com/gangwayais/gangway-feeder/main}"

# Every system path goes through GF_ROOT and every system command can be swapped,
# so the installer can be tested on a laptop with stand-ins. Leave them empty on a Pi.
ROOT="${GF_ROOT:-}"
SYSTEMCTL="${GF_SYSTEMCTL:-systemctl}"
JOURNALCTL="${GF_JOURNALCTL:-journalctl}"
USERADD="${GF_USERADD:-useradd}"
USERDEL="${GF_USERDEL:-userdel}"
ID_CMD="${GF_ID:-id}"
CURL="${GF_CURL:-curl}"

SERVICE="gangway-feeder"
SVC_USER="gangway-feeder"
APP_DIR="$ROOT/opt/gangway-feeder"
APP="$APP_DIR/gangway_feeder.py"
CONF="$ROOT/etc/gangway-feeder.conf"
UNIT="$ROOT/etc/systemd/system/$SERVICE.service"

say()  { printf '%s\n' "$*"; }
fail() { printf 'gangway-feeder install: %s\n' "$*" >&2; exit 1; }

usage() {
    cat <<EOF
Gangway AIS feeder installer

  sudo bash install.sh [--key KEY] [--udp PORT] [--tcp HOST:PORT] [--serial DEVICE] [--baud N] [--send-own]
  sudo bash install.sh --status
  sudo bash install.sh --uninstall

Get your station key on $FEED_US
Run it again at any time to update the program; your settings are kept unless you give new ones.
EOF
}

# ---------------------------------------------------------------------------
# Settings: start from the existing config file, then apply what was given.
# ---------------------------------------------------------------------------

KEY=""
UDP="10110"
TCP=""
SERIAL=""
BAUD="38400"
SEND_OWN="false"
INTERVAL="30"

read_existing_config() {
    [ -f "$CONF" ] || return 0
    # Read known KEY=VALUE lines only; the file is never run as a script.
    while IFS='=' read -r name value; do
        case "$name" in
            GANGWAY_KEY)        KEY="$value" ;;
            GANGWAY_UDP_LISTEN) UDP="$value" ;;
            GANGWAY_TCP)        TCP="$value" ;;
            GANGWAY_SERIAL)     SERIAL="$value" ;;
            GANGWAY_BAUD)       BAUD="$value" ;;
            GANGWAY_SEND_OWN)   SEND_OWN="$value" ;;
            GANGWAY_INTERVAL)   INTERVAL="$value" ;;
        esac
    done < "$CONF"
}

key_is_valid() {
    printf '%s' "$1" | grep -Eq '^gw[0-9a-f]{32}$'
}

ask_key_on_terminal() {
    # When piped from curl, standard input is this script: ask on the terminal instead.
    [ "${GF_NO_TTY:-}" = "1" ] && return 0
    if (exec </dev/tty) 2>/dev/null; then
        printf 'Your station key (from %s): ' "$FEED_US" >/dev/tty
        IFS= read -r KEY </dev/tty || KEY=""
    fi
}

# ---------------------------------------------------------------------------
# Install
# ---------------------------------------------------------------------------

fetch_program() {
    # From a checkout: copy the program next to this script. Otherwise download it.
    tmp="$1"
    here=""
    if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
        here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    fi
    if [ -n "$here" ] && [ -f "$here/gangway_feeder.py" ]; then
        cp "$here/gangway_feeder.py" "$tmp"
    else
        "$CURL" -fsSL "$SOURCE_URL/gangway_feeder.py" -o "$tmp" \
            || fail "could not download the feeder from $SOURCE_URL"
    fi
    # Check that what we got is the feeder and is valid Python before replacing anything.
    grep -q '^VERSION = ' "$tmp" || fail "the downloaded file is not the Gangway AIS feeder"
    "$PYTHON" -c 'import ast, sys; ast.parse(open(sys.argv[1]).read())' "$tmp" \
        || fail "the downloaded feeder is damaged; nothing was changed"
}

write_config() {
    mkdir -p "$(dirname "$CONF")"
    (
        umask 077
        cat > "$CONF.new" <<EOF
# Gangway AIS feeder settings. After a change: sudo systemctl restart $SERVICE
# Your station page and key: $FEED_US
GANGWAY_KEY=$KEY
GANGWAY_UDP_LISTEN=$UDP
GANGWAY_TCP=$TCP
GANGWAY_SERIAL=$SERIAL
GANGWAY_BAUD=$BAUD
GANGWAY_SEND_OWN=$SEND_OWN
GANGWAY_INTERVAL=$INTERVAL
EOF
    )
    chmod 600 "$CONF.new"
    mv "$CONF.new" "$CONF"
}

write_unit() {
    # Serial receivers need the device; everything else runs with no devices at all.
    if [ -n "$SERIAL" ]; then
        devices="SupplementaryGroups=dialout
DevicePolicy=closed
DeviceAllow=$SERIAL rw"
    else
        devices="PrivateDevices=yes"
    fi
    mkdir -p "$(dirname "$UNIT")"
    cat > "$UNIT.new" <<EOF
[Unit]
Description=Gangway AIS feeder (sends your station's AIS to Gangway AIS)
Documentation=https://github.com/gangwayais/gangway-feeder
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=$SVC_USER
Group=$SVC_USER
# Settings are read by systemd (the file is readable by root only).
EnvironmentFile=/etc/gangway-feeder.conf
Environment=GANGWAY_CONFIG=none
Environment=PYTHONUNBUFFERED=1
ExecStart=$PYTHON /opt/gangway-feeder/gangway_feeder.py
Restart=always
RestartSec=10
# Exit code 2 means a missing or wrong setting (for example no key): do not loop.
RestartPreventExitStatus=2

# Hardening: the feeder only needs the network (and the serial port, if used).
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
$devices
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
RestrictNamespaces=yes
RestrictRealtime=yes
RestrictSUIDSGID=yes
LockPersonality=yes
MemoryDenyWriteExecute=yes
SystemCallArchitectures=native
CapabilityBoundingSet=
AmbientCapabilities=

[Install]
WantedBy=multi-user.target
EOF
    chmod 644 "$UNIT.new"
    mv "$UNIT.new" "$UNIT"
}

ensure_user() {
    if ! "$ID_CMD" "$SVC_USER" >/dev/null 2>&1; then
        "$USERADD" --system --no-create-home --home-dir /nonexistent \
            --shell /usr/sbin/nologin --user-group "$SVC_USER"
    fi
}

receiver_hint() {
    udp_port="${UDP##*:}"
    say ""
    say "Point your receiver at the feeder:"
    if [ -n "$UDP" ] && [ "$UDP" != "off" ]; then
        say "  AIS-catcher   add:  -u localhost $udp_port"
        say "  rtl_ais       add:  -h localhost -P $udp_port"
    fi
    if [ -n "$TCP" ]; then
        say "  TCP           reading from $TCP"
    fi
    if [ -n "$SERIAL" ]; then
        say "  Serial        reading $SERIAL at $BAUD baud"
    fi
    say ""
    say "Then open your station page on $FEED_US"
    say "Check the service with:  sudo bash install.sh --status   (or: journalctl -u $SERVICE -f)"
}

do_install() {
    read_existing_config

    # Apply what was given now, over the saved settings.
    [ -n "$ARG_KEY" ] && KEY="$ARG_KEY"
    [ -z "$ARG_KEY" ] && [ -n "${GANGWAY_KEY:-}" ] && KEY="$GANGWAY_KEY"
    [ -n "$ARG_UDP" ] && UDP="$ARG_UDP"
    [ -n "$ARG_TCP" ] && TCP="$ARG_TCP"
    [ -n "$ARG_SERIAL" ] && SERIAL="$ARG_SERIAL"
    [ -n "$ARG_BAUD" ] && BAUD="$ARG_BAUD"
    [ -n "$ARG_SEND_OWN" ] && SEND_OWN="$ARG_SEND_OWN"
    [ "$TCP" = "none" ] && TCP=""
    [ "$SERIAL" = "none" ] && SERIAL=""

    if [ -z "$KEY" ]; then
        ask_key_on_terminal
    fi
    KEY="$(printf '%s' "$KEY" | tr -d '[:space:]')"

    # The station key is mandatory. Check everything before writing anything.
    if [ -z "$KEY" ]; then
        fail "No station key. Get yours on $FEED_US and run again with --key, or set GANGWAY_KEY."
    fi
    if ! key_is_valid "$KEY"; then
        fail "That is not a valid station key. A key is gw followed by 32 characters 0-9 a-f. Copy yours from $FEED_US"
    fi
    case "$UDP" in
        off|[0-9]*|*:[0-9]*) ;;
        *) fail "--udp wants a port number, for example 10110" ;;
    esac
    if [ -n "$TCP" ]; then
        case "$TCP" in *:[0-9]*) ;; *) fail "--tcp wants host:port, for example localhost:10110" ;; esac
    fi
    if [ -n "$SERIAL" ]; then
        case "$SERIAL" in /dev/*) ;; *) fail "--serial wants a device, for example /dev/ttyACM0" ;; esac
    fi
    case "$BAUD" in *[!0-9]*|"") fail "--baud wants a number, for example 38400" ;; esac

    PYTHON="${GF_PYTHON:-$(command -v python3 || true)}"
    [ -n "$PYTHON" ] || fail "python3 is needed: sudo apt-get install -y python3"
    "$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' \
        || fail "python 3.9 or newer is needed"

    tmp="$(mktemp "${TMPDIR:-/tmp}/gangway-feeder.XXXXXX")"
    trap 'rm -f "$tmp"' EXIT
    fetch_program "$tmp"

    say "Installing the Gangway AIS feeder (key gw...${KEY#"${KEY%????}"})"
    ensure_user
    mkdir -p "$APP_DIR"
    chmod 755 "$APP_DIR"
    cp "$tmp" "$APP.new"
    chmod 644 "$APP.new"
    mv "$APP.new" "$APP"
    write_config
    write_unit

    "$SYSTEMCTL" daemon-reload
    "$SYSTEMCTL" enable "$SERVICE" >/dev/null 2>&1 || "$SYSTEMCTL" enable "$SERVICE"
    "$SYSTEMCTL" restart "$SERVICE"
    say "The feeder is installed and running."
    receiver_hint
}

do_uninstall() {
    "$SYSTEMCTL" disable --now "$SERVICE" >/dev/null 2>&1 || true
    rm -f "$UNIT" "$CONF"
    rm -rf "$APP_DIR"
    "$SYSTEMCTL" daemon-reload || true
    if "$ID_CMD" "$SVC_USER" >/dev/null 2>&1; then
        "$USERDEL" "$SVC_USER" || true
    fi
    say "The Gangway AIS feeder is removed. Nothing more is sent from this computer."
}

do_status() {
    "$SYSTEMCTL" status "$SERVICE" --no-pager || true
    "$JOURNALCTL" -u "$SERVICE" -n 20 --no-pager || true
}

main() {
    ACTION="install"
    ARG_KEY=""; ARG_UDP=""; ARG_TCP=""; ARG_SERIAL=""; ARG_BAUD=""; ARG_SEND_OWN=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --key)       [ $# -ge 2 ] || fail "--key needs a value"; ARG_KEY="$2"; shift 2 ;;
            --udp)       [ $# -ge 2 ] || fail "--udp needs a value"; ARG_UDP="$2"; shift 2 ;;
            --tcp)       [ $# -ge 2 ] || fail "--tcp needs a value"; ARG_TCP="$2"; shift 2 ;;
            --serial)    [ $# -ge 2 ] || fail "--serial needs a value"; ARG_SERIAL="$2"; shift 2 ;;
            --baud)      [ $# -ge 2 ] || fail "--baud needs a value"; ARG_BAUD="$2"; shift 2 ;;
            --send-own)  ARG_SEND_OWN="true"; shift ;;
            --uninstall) ACTION="uninstall"; shift ;;
            --status)    ACTION="status"; shift ;;
            -h|--help)   usage; exit 0 ;;
            *)           fail "unknown option $1 (try --help)" ;;
        esac
    done

    if [ -z "$ROOT" ] && [ "$(id -u)" != "0" ]; then
        fail "please run as root, for example: sudo bash install.sh"
    fi

    case "$ACTION" in
        install)   do_install ;;
        uninstall) do_uninstall ;;
        status)    do_status ;;
    esac
}

# Everything runs from here, so a half-downloaded script does nothing.
main "$@"
