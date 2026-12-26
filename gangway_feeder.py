#!/usr/bin/env python3
"""Gangway AIS feeder.

Sends the AIS sentences your receiver hears to Gangway AIS, under your station key.

  Inputs   UDP listen, TCP client and/or a serial port (for example a dAISy).
  Output   HTTPS POST to https://ais.gangway.app/api/ingest, gzip, every 30 seconds,
           with the header "Authorization: Bearer <your station key>".

A station key is required. Without one the feeder sends nothing and stops.
Get yours on https://gangwayais.com/stations/feed-us/

Settings come from environment variables, or from /etc/gangway-feeder.conf
(KEY=VALUE lines). Environment variables win over the file.

  GANGWAY_KEY          your station key (gw followed by 32 characters 0-9 a-f)   required
  GANGWAY_UDP_LISTEN   UDP address to listen on, "off" to disable               10110 (all addresses)
  GANGWAY_TCP          host:port to read NMEA from (comma separated for more)   none
  GANGWAY_SERIAL       serial device, for example /dev/ttyACM0                  none
  GANGWAY_BAUD         serial speed                                             38400
  GANGWAY_INTERVAL     seconds between posts, 5 to 120                          30
  GANGWAY_SEND_OWN     true to also send your own vessel (VDO)                   false
  GANGWAY_HOST         intake host name                                         ais.gangway.app
  GANGWAY_URL          full intake URL (overrides GANGWAY_HOST, for tests)      none
  GANGWAY_HEALTH_FILE  file touched after each accepted post                    /tmp/gangway-feeder.ok
  GANGWAY_CONFIG       config file, or "none"                                   /etc/gangway-feeder.conf

Usage:
  gangway_feeder.py              run the feeder
  gangway_feeder.py --check      listen 20 seconds and count AIS sentences; sends nothing
  gangway_feeder.py --health     exit 0 if a post was accepted in the last 10 minutes
  gangway_feeder.py --version

Standard library only. Python 3.9 or newer.
Copyright (c) 2026 Gangway AIS. MIT licence.
"""

import gzip
import http.client
import ipaddress
import json
import os
import re
import select
import signal
import socket
import ssl
import sys
import threading
import time
from collections import deque
from urllib.parse import urljoin, urlsplit

VERSION = "1.0.0"
FEED_US = "https://gangwayais.com/stations/feed-us/"
DEFAULT_HOST = "ais.gangway.app"
DEFAULT_CONFIG = "/etc/gangway-feeder.conf"
DEFAULT_HEALTH = "/tmp/gangway-feeder.ok"
DEFAULT_UDP = "10110"

NO_KEY_MESSAGE = "No station key. Get yours on %s and set GANGWAY_KEY." % FEED_US

# An AIS sentence: optional NMEA 4.0 tag block, then !AIVDM / !AIVDO (any talker).
AIS_RE = re.compile(r"^(\\[^\\]{1,200}\\)?[!$][A-Z]{2}VD([MO]),[^\r\n]{5,200}$")
KEY_RE = re.compile(r"^gw[0-9a-f]{32}$")

MAX_BATCH_LINES = 20000          # the intake reads at most 20000 lines per post
MAX_BATCH_BYTES = 1_900_000      # and at most 2 MB; stay a little under
MAX_AGE = 120.0                  # unsent sentences older than this are dropped
MAX_BUFFER = 100_000             # memory cap for unsent sentences
AUTH_BACKOFF = 300.0             # wait after the intake refuses the key
SUMMARY_EVERY = 300.0            # one summary line every 5 minutes
HEALTH_MAX_AGE = 600.0           # --health: last accepted post at most 10 minutes ago
MAX_REDIRECTS = 5


# ----------------------------------------------------------------------------
# Logging: one short line per event, flushed at once (journald and Docker add
# their own timestamps, but a plain terminal run is easier to read with one).
# ----------------------------------------------------------------------------

def log(msg):
    print("%s gangway-feeder: %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg), flush=True)


def die(msg, code=2):
    print("gangway-feeder: " + msg, file=sys.stderr, flush=True)
    sys.exit(code)


def mask_key(key):
    if not key:
        return "(none)"
    return "gw\u2026" + key[-4:] if len(key) > 6 else "(too short)"


# ----------------------------------------------------------------------------
# Settings
# ----------------------------------------------------------------------------

def read_config_file(path, explicit):
    """Read KEY=VALUE lines. Missing or unreadable files are fine unless named on purpose."""
    values = {}
    try:
        with open(path, encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                    v = v[1:-1]
                values[k] = v
    except FileNotFoundError:
        if explicit:
            die("config file %s not found" % path)
    except PermissionError:
        if explicit:
            die("cannot read config file %s (permission denied)" % path)
    return values


def truthy(v):
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def parse_hostport(text, default_host):
    """'10110' -> (default_host, 10110); 'host:port' -> (host, port); '[::1]:10110' too."""
    t = text.strip()
    if t.startswith("["):
        host, _, rest = t[1:].partition("]")
        port = rest.lstrip(":")
    elif t.count(":") == 1:
        host, port = t.split(":")
    elif t.isdigit():
        host, port = "", t
    else:
        raise ValueError("expected host:port, got %r" % text)
    if not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError("bad port in %r" % text)
    return (host or default_host), int(port)


class Settings:
    def __init__(self, env, argv_config=None):
        cfg_path = argv_config or env.get("GANGWAY_CONFIG") or DEFAULT_CONFIG
        explicit = bool(argv_config or env.get("GANGWAY_CONFIG"))
        file_values = {} if cfg_path.lower() == "none" else read_config_file(cfg_path, explicit)

        def get(name, default=""):
            v = env.get(name)
            if v is None:
                v = file_values.get(name, default)
            return v

        self.fast = truthy(env.get("GANGWAY_TEST_FAST", ""))   # test-only timings
        self.key = get("GANGWAY_KEY").strip()
        self.udp = get("GANGWAY_UDP_LISTEN", DEFAULT_UDP).strip()
        if self.udp.lower() in ("", "off", "none", "no", "false"):
            self.udp = ""
        self.tcp = [t.strip() for t in get("GANGWAY_TCP").split(",") if t.strip()]
        self.serial = get("GANGWAY_SERIAL").strip()
        self.baud = int(get("GANGWAY_BAUD", "38400") or 38400)
        self.send_own = truthy(get("GANGWAY_SEND_OWN", "false"))
        self.health_file = get("GANGWAY_HEALTH_FILE", DEFAULT_HEALTH) or DEFAULT_HEALTH

        lo = 0.2 if self.fast else 5.0
        try:
            interval = float(get("GANGWAY_INTERVAL", "30") or 30)
        except ValueError:
            die("GANGWAY_INTERVAL must be a number of seconds (5 to 120)")
        self.interval = min(120.0, max(lo, interval))

        def fast_value(name, normal):
            if self.fast and env.get(name):
                return float(env[name])
            return normal

        self.max_age = fast_value("GANGWAY_TEST_MAX_AGE", MAX_AGE)
        self.auth_backoff = fast_value("GANGWAY_TEST_AUTH_BACKOFF", AUTH_BACKOFF)
        self.summary_every = fast_value("GANGWAY_TEST_SUMMARY", SUMMARY_EVERY)

        url = get("GANGWAY_URL").strip()
        if url:
            if urlsplit(url).scheme not in ("http", "https"):
                die("GANGWAY_URL must start with https://")
            self.url = url
        else:
            host = (get("GANGWAY_HOST", DEFAULT_HOST) or DEFAULT_HOST).strip()
            if not re.match(r"^[A-Za-z0-9.-]+(:\d+)?$", host):
                die("GANGWAY_HOST must be a host name, for example %s" % DEFAULT_HOST)
            try:
                ipaddress.ip_address(host.split(":")[0])
                die("GANGWAY_HOST must be a host name, not an address: use %s" % DEFAULT_HOST)
            except ValueError:
                pass
            self.url = "https://%s/api/ingest" % host

    def inputs_text(self):
        parts = []
        if self.udp:
            h, p = parse_hostport(self.udp, "0.0.0.0")
            parts.append("UDP %s" % (p if h in ("0.0.0.0", "::") else "%s:%s" % (h, p)))
        parts += ["TCP %s" % t for t in self.tcp]
        if self.serial:
            parts.append("serial %s at %d baud" % (self.serial, self.baud))
        return ", ".join(parts) or "nothing"


def key_problem(key):
    """Return a message if the key is missing or plainly wrong, else None."""
    if not key or not key.strip():
        return NO_KEY_MESSAGE
    if not KEY_RE.match(key):
        return ("The station key %r is not a valid key. A key is gw followed by 32 characters "
                "0-9 a-f. Copy yours from %s and set GANGWAY_KEY."
                % (key if len(key) <= 12 else mask_key(key), FEED_US))
    return None


# ----------------------------------------------------------------------------
# Inbox: received AIS sentences waiting to be sent. Old ones expire.
# ----------------------------------------------------------------------------

class Inbox:
    def __init__(self, send_own, max_lines=MAX_BUFFER):
        self.send_own = send_own
        self.max_lines = max_lines
        self.lock = threading.Lock()
        self.queue = deque()             # (monotonic time received, sentence)
        self.heard = 0                   # AIS sentences received (window, reset by summary)
        self.vdm = 0
        self.vdo = 0
        self.other = 0
        self.by_source = {}
        self.dropped_old = 0
        self.dropped_full = 0

    def feed_text(self, text, source):
        now = time.monotonic()
        with self.lock:
            for raw in text.splitlines():
                line = raw.strip()
                if not line:
                    continue
                m = AIS_RE.match(line)
                if not m:
                    self.other += 1
                    continue
                self.heard += 1
                self.by_source[source] = self.by_source.get(source, 0) + 1
                if m.group(2) == "O":
                    self.vdo += 1
                    if not self.send_own:
                        continue
                else:
                    self.vdm += 1
                self.queue.append((now, line))
            while len(self.queue) > self.max_lines:
                self.queue.popleft()
                self.dropped_full += 1

    def feed(self, data, source):
        self.feed_text(data.decode("ascii", "replace"), source)

    def expire(self, max_age):
        cutoff = time.monotonic() - max_age
        with self.lock:
            while self.queue and self.queue[0][0] < cutoff:
                self.queue.popleft()
                self.dropped_old += 1

    def take(self, max_lines=MAX_BATCH_LINES, max_bytes=MAX_BATCH_BYTES):
        out, size = [], 0
        with self.lock:
            while self.queue and len(out) < max_lines:
                n = len(self.queue[0][1]) + 1
                if out and size + n > max_bytes:
                    break
                out.append(self.queue.popleft())
                size += n
        return out

    def put_back(self, items):
        with self.lock:
            self.queue.extendleft(reversed(items))
            while len(self.queue) > self.max_lines:
                self.queue.popleft()
                self.dropped_full += 1

    def __len__(self):
        with self.lock:
            return len(self.queue)


class LineSplitter:
    """Turns a byte stream (TCP, serial) into whole lines."""

    def __init__(self):
        self.buf = b""

    def push(self, data):
        self.buf += data
        if b"\n" not in self.buf:
            if len(self.buf) > 4096:     # no newline in 4 kB: not NMEA, start over
                self.buf = b""
            return b""
        head, _, self.buf = self.buf.rpartition(b"\n")
        return head


# ----------------------------------------------------------------------------
# Inputs
# ----------------------------------------------------------------------------

class UdpInput:
    def __init__(self, spec, inbox, stop):
        self.host, self.port = parse_hostport(spec, "0.0.0.0")
        self.name = "UDP %s" % self.port
        self.inbox, self.stop = inbox, stop
        self.sock = None

    def open(self):
        """Bind now, so a busy port is reported at start and not in a thread."""
        if self.host in ("0.0.0.0", "::", "*"):
            # Listen on IPv6 and IPv4 together where the system allows it,
            # so "localhost" works whichever way it resolves.
            try:
                s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
                s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind(("::", self.port))
                self.sock = s
            except OSError:
                self.sock = None
            if self.sock is None:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind(("0.0.0.0", self.port))
                self.sock = s
        else:
            fam, _, _, _, addr = socket.getaddrinfo(self.host, self.port, 0, socket.SOCK_DGRAM)[0]
            s = socket.socket(fam, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(addr)
            self.sock = s
        self.sock.settimeout(1.0)

    def run(self):
        while not self.stop.is_set():
            try:
                data, _ = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError as e:
                log("UDP input error: %s" % e)
                time.sleep(1)
                continue
            self.inbox.feed(data, self.name)
        self.sock.close()


class TcpInput:
    def __init__(self, spec, inbox, stop):
        self.host, self.port = parse_hostport(spec, "localhost")
        self.name = "TCP %s:%d" % (self.host, self.port)
        self.inbox, self.stop = inbox, stop

    def open(self):
        pass

    def run(self):
        backoff = 2.0
        warned = False
        while not self.stop.is_set():
            try:
                s = socket.create_connection((self.host, self.port), timeout=10)
            except OSError as e:
                if not warned:
                    log("cannot connect to %s (%s); trying again" % (self.name, e))
                    warned = True
                self.stop.wait(backoff)
                backoff = min(60.0, backoff * 2)
                continue
            log("connected to %s" % self.name)
            warned = False
            backoff = 2.0
            s.settimeout(1.0)
            split = LineSplitter()
            try:
                while not self.stop.is_set():
                    try:
                        data = s.recv(65536)
                    except socket.timeout:
                        continue
                    if not data:
                        break
                    lines = split.push(data)
                    if lines:
                        self.inbox.feed(lines, self.name)
            except OSError as e:
                log("%s: %s" % (self.name, e))
            finally:
                s.close()
            if not self.stop.is_set():
                log("%s closed; reconnecting" % self.name)
                self.stop.wait(backoff)


class SerialInput:
    def __init__(self, device, baud, inbox, stop):
        self.device, self.baud = device, baud
        self.name = "serial %s" % device
        self.inbox, self.stop = inbox, stop

    def open(self):
        import termios  # noqa: F401  (fail early on systems without termios)
        if not hasattr(termios, "B%d" % self.baud):
            die("serial speed %d is not supported" % self.baud)

    def _open_port(self):
        import termios
        fd = os.open(self.device, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        attrs = termios.tcgetattr(fd)
        speed = getattr(termios, "B%d" % self.baud)
        attrs[0] = 0                                                   # iflag: raw
        attrs[1] = 0                                                   # oflag: raw
        attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL        # 8N1, ignore modem lines
        attrs[3] = 0                                                   # lflag: no echo, no canon
        attrs[4] = attrs[5] = speed
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        return fd

    def run(self):
        backoff = 2.0
        warned = False
        while not self.stop.is_set():
            try:
                fd = self._open_port()
            except OSError as e:
                if not warned:
                    log("cannot open %s (%s); trying again" % (self.name, e))
                    warned = True
                self.stop.wait(backoff)
                backoff = min(30.0, backoff * 2)
                continue
            log("reading %s at %d baud" % (self.name, self.baud))
            warned = False
            backoff = 2.0
            split = LineSplitter()
            try:
                while not self.stop.is_set():
                    r, _, _ = select.select([fd], [], [], 1.0)
                    if not r:
                        continue
                    data = os.read(fd, 4096)
                    if not data:
                        break
                    lines = split.push(data)
                    if lines:
                        self.inbox.feed(lines, self.name)
            except OSError as e:
                log("%s: %s" % (self.name, e))
            finally:
                os.close(fd)
            if not self.stop.is_set():
                self.stop.wait(backoff)


def build_inputs(s, inbox, stop):
    inputs = []
    if s.udp:
        inputs.append(UdpInput(s.udp, inbox, stop))
    for t in s.tcp:
        inputs.append(TcpInput(t, inbox, stop))
    if s.serial:
        inputs.append(SerialInput(s.serial, s.baud, inbox, stop))
    return inputs


def start_inputs(inputs):
    for i in inputs:
        try:
            i.open()
        except (OSError, ValueError) as e:
            die("cannot open %s: %s" % (i.name, e))
    for i in inputs:
        threading.Thread(target=i.run, name=i.name, daemon=True).start()


# ----------------------------------------------------------------------------
# Sending
# ----------------------------------------------------------------------------

# Where systems keep their certificate authorities, for a Python that ships without its own list
# (python.org builds on macOS until "Install Certificates" is run). Verification always stays on.
CA_FILES = (
    "/etc/ssl/cert.pem",                                  # macOS, Alpine, BSD
    "/etc/ssl/certs/ca-certificates.crt",                 # Debian, Ubuntu, Raspberry Pi OS
    "/etc/pki/tls/certs/ca-bundle.crt",                   # Fedora, RHEL
    "/opt/homebrew/etc/ca-certificates/cert.pem",         # Homebrew on Apple silicon
    "/usr/local/etc/ca-certificates/cert.pem",            # Homebrew on Intel
)


def tls_context(ca_files=CA_FILES):
    """A verifying TLS context. If Python found no certificate authorities of its own, borrow the system's list."""
    ctx = ssl.create_default_context()
    if ctx.cert_store_stats().get("x509_ca", 0):
        return ctx
    found = []
    try:
        import certifi  # optional: present on many systems, never required
        found.append(certifi.where())
    except Exception:
        pass
    found += [f for f in ca_files if os.path.isfile(f)]
    for f in found:
        try:
            ctx.load_verify_locations(cafile=f)
        except (OSError, ssl.SSLError):
            continue
        if ctx.cert_store_stats().get("x509_ca", 0):
            return ctx
    log("this Python has no list of certificate authorities, so HTTPS cannot be checked; "
        "on a Mac run 'Install Certificates.command' from the Python folder, or set SSL_CERT_FILE")
    return ctx


class Sender:
    def __init__(self, url, key):
        self.url = url               # becomes the 308 target once the intake moves
        self.key = key
        self.ctx = tls_context()

    def _post_once(self, url, body, timeout):
        u = urlsplit(url)
        path = (u.path or "/") + ("?" + u.query if u.query else "")
        # A fresh connection each time: the host name is looked up again on every post.
        if u.scheme == "https":
            conn = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=timeout, context=self.ctx)
        else:
            conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
        try:
            conn.request("POST", path, body=body, headers={
                "Authorization": "Bearer " + self.key,
                "Content-Type": "text/plain; charset=utf-8",
                "Content-Encoding": "gzip",
                "User-Agent": "gangway-feeder/" + VERSION,
            })
            r = conn.getresponse()
            data = r.read(65536)
            return r.status, r.getheader("Location"), data
        finally:
            conn.close()

    def post(self, body, timeout=30):
        """POST the body; follow 307/308 keeping POST and body. Returns (status, reply dict or text)."""
        url = self.url
        for _ in range(MAX_REDIRECTS + 1):
            status, location, data = self._post_once(url, body, timeout)
            if status in (307, 308) and location:
                nxt = urljoin(url, location)
                if urlsplit(url).scheme == "https" and urlsplit(nxt).scheme != "https":
                    return status, "refused to follow a redirect away from https"
                if status == 308 and nxt != self.url:
                    log("the intake has moved to %s; using it from now on" % urlsplit(nxt).netloc)
                    self.url = nxt
                url = nxt
                continue
            try:
                return status, json.loads(data.decode("utf-8", "replace") or "{}")
            except ValueError:
                return status, data.decode("utf-8", "replace")[:200]
        return 0, "too many redirects"


def touch(path):
    try:
        with open(path, "w") as f:
            f.write("%d\n" % time.time())
    except OSError:
        pass


class Feeder:
    def __init__(self, s):
        self.s = s
        self.stop = threading.Event()
        self.inbox = Inbox(s.send_own)
        self.sender = Sender(s.url, s.key)
        self.auth_blocked_until = 0.0
        self.sent = 0
        self.batches = 0
        self.last_reply = "none yet"
        self.station = None
        self.fail_streak = 0
        self.last_fail_log = 0.0

    def send_batch(self, items):
        body = gzip.compress(("\n".join(line for _, line in items) + "\n").encode("ascii", "replace"))
        try:
            status, reply = self.sender.post(body)
        except (OSError, http.client.HTTPException) as e:
            status, reply = 0, str(e) or e.__class__.__name__
        now = time.monotonic()

        if status == 200 and isinstance(reply, dict) and reply.get("ok"):
            self.sent += len(items)
            self.batches += 1
            self.last_reply = "ok"
            if self.fail_streak:
                log("reached Gangway AIS again")
            self.fail_streak = 0
            touch(self.s.health_file)
            if self.station is None:
                self.station = reply.get("station") or "?"
                log("first batch accepted for station %s (%s sentences)"
                    % (self.station, reply.get("accepted", len(items))))
            return True

        if status == 401:
            self.last_reply = "key refused"
            self.auth_blocked_until = now + self.s.auth_backoff
            log("Gangway AIS did not accept the station key %s. Check the key on %s "
                "and set GANGWAY_KEY. Trying again in %s."
                % (mask_key(self.s.key), FEED_US, human_secs(self.s.auth_backoff)))
            return False                                   # these sentences are dropped

        if status == 0 or status == 429 or status >= 500:
            self.last_reply = "failed (%s)" % (status or reply)
            self.inbox.put_back(items)                     # kept, but only while fresh
            self.fail_streak += 1
            if self.fail_streak == 1 or now - self.last_fail_log > self.s.summary_every:
                self.last_fail_log = now
                log("could not deliver to %s: %s; keeping the last %s of data and trying again"
                    % (urlsplit(self.sender.url).netloc, status or reply, human_secs(self.s.max_age)))
            return False

        self.last_reply = "refused (%s)" % status
        detail = reply.get("error") if isinstance(reply, dict) else reply
        log("the intake refused a batch (%s %s); dropping it" % (status, detail))
        return False

    def flush(self, max_batches=10):
        self.inbox.expire(self.s.max_age)
        if time.monotonic() < self.auth_blocked_until:
            return
        for _ in range(max_batches):
            items = self.inbox.take()
            if not items or not self.send_batch(items):
                return

    def summary(self):
        ib = self.inbox
        with ib.lock:
            heard, dropped = ib.heard, ib.dropped_old + ib.dropped_full
            ib.heard = ib.vdm = ib.vdo = ib.other = ib.dropped_old = ib.dropped_full = 0
            ib.by_source.clear()
        if heard == 0 and self.sent == 0:
            log("no AIS sentences received in the last %s; check that your receiver sends to %s"
                % (human_secs(self.s.summary_every), self.s.inputs_text()))
        else:
            line = "sent %d sentences in %d batches, last reply %s" % (self.sent, self.batches, self.last_reply)
            if dropped:
                line += " (%d too old to send, dropped)" % dropped
            log(line)
        self.sent = self.batches = 0

    def run(self):
        s = self.s
        inputs = build_inputs(s, self.inbox, self.stop)
        if not inputs:
            die("no input configured: set GANGWAY_UDP_LISTEN, GANGWAY_TCP or GANGWAY_SERIAL")
        start_inputs(inputs)
        log("Gangway AIS feeder %s started: listening on %s; sending to %s every %s with key %s"
            % (VERSION, s.inputs_text(), urlsplit(s.url).netloc, human_secs(s.interval), mask_key(s.key)))
        if s.send_own:
            log("your own vessel (VDO) is sent too (GANGWAY_SEND_OWN=true)")
        next_send = time.monotonic() + s.interval
        next_summary = time.monotonic() + s.summary_every
        while not self.stop.is_set():
            now = time.monotonic()
            self.stop.wait(max(0.05, min(next_send, next_summary) - now))
            now = time.monotonic()
            if now >= next_send:
                self.flush()
                next_send = now + s.interval
            if now >= next_summary:
                self.summary()
                next_summary = now + s.summary_every
        # Stopping: one quick last post of what is waiting.
        if len(self.inbox) and time.monotonic() >= self.auth_blocked_until:
            items = self.inbox.take()
            try:
                self.sender.post(gzip.compress(("\n".join(l for _, l in items) + "\n").encode()), timeout=5)
            except (OSError, http.client.HTTPException):
                pass
        log("stopped")


def human_secs(x):
    if x >= 60 and x % 60 == 0:
        m = int(x // 60)
        return "%d minute%s" % (m, "" if m == 1 else "s")
    return ("%g s" % x)


# ----------------------------------------------------------------------------
# --check and --health
# ----------------------------------------------------------------------------

def run_check(s, seconds):
    stop = threading.Event()
    inbox = Inbox(send_own=True)
    inputs = build_inputs(s, inbox, stop)
    if not inputs:
        die("no input configured: set GANGWAY_UDP_LISTEN, GANGWAY_TCP or GANGWAY_SERIAL")
    start_inputs(inputs)
    print("Listening for %g seconds on %s. Nothing is sent." % (seconds, s.inputs_text()), flush=True)
    try:
        stop.wait(seconds)
    except KeyboardInterrupt:
        pass
    stop.set()
    with inbox.lock:
        heard, vdm, vdo, other, by = inbox.heard, inbox.vdm, inbox.vdo, inbox.other, dict(inbox.by_source)
    print("AIS sentences heard: %d (other vessels %d, own vessel %d). Other lines ignored: %d."
          % (heard, vdm, vdo, other))
    for name, n in sorted(by.items()):
        print("  %-28s %d" % (name, n))
    if heard:
        print("Your receiver reaches the feeder.")
        if vdo and not s.send_own:
            print("Own vessel sentences (VDO) stay on board unless GANGWAY_SEND_OWN=true.")
        if not s.key:
            print("Next: get your station key on %s and set GANGWAY_KEY." % FEED_US)
        elif key_problem(s.key):
            print("Next: " + key_problem(s.key))
        return 0
    print("No AIS sentences arrived. Check that your receiver sends to %s." % s.inputs_text())
    return 1


def run_health(s):
    try:
        age = time.time() - os.path.getmtime(s.health_file)
    except OSError:
        return 1
    return 0 if age < HEALTH_MAX_AGE else 1


# ----------------------------------------------------------------------------

def main(argv):
    args = list(argv)
    if "-h" in args or "--help" in args:
        print(__doc__)
        return 0
    if "--version" in args:
        print("gangway-feeder " + VERSION)
        return 0
    config = None
    if "--config" in args:
        i = args.index("--config")
        if i + 1 >= len(args):
            die("--config needs a file name")
        config = args[i + 1]
        del args[i:i + 2]
    seconds = 20.0
    if "--seconds" in args:
        i = args.index("--seconds")
        seconds = float(args[i + 1])
        del args[i:i + 2]
    unknown = [a for a in args if a not in ("--check", "--health")]
    if unknown:
        die("unknown option %s (try --help)" % unknown[0])

    s = Settings(os.environ, config)
    if "--health" in args:
        return run_health(s)
    if "--check" in args:
        return run_check(s, seconds)

    # The station key is mandatory: no key, nothing is sent at all.
    problem = key_problem(s.key)
    if problem:
        die(problem)

    feeder = Feeder(s)

    def on_signal(signum, frame):
        feeder.stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    feeder.run()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
