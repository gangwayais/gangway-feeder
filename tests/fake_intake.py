#!/usr/bin/env python3
"""A stand-in for the Gangway AIS intake, for local tests only. It never talks to the real server.

It copies the behaviour of the real /api/ingest door:
  POST /api/ingest?key=KEY  or  Authorization: Bearer KEY
  body: NMEA lines (one per line) or AIS-catcher JSON, optionally gzip
  replies {"ok":true,"station":"port:10200","accepted":N,"ignored":M}, 401 for an unknown key,
  405 for other methods, 413 above 2 MB.
It also counts any plain UDP that reaches it, so a test can prove nothing went out by UDP.

  GET /stats   -> counters (http_batches, http_accepted, refused, udp_lines, any_request, ...)
  GET /reset   -> clears the counters

Usage: fake-intake.py [--http 18080] [--udp 18081] [--key gw0123...] [--redirect]
  --redirect makes /api/ingest answer 308 to /api/ingest2 once, to test that senders follow a moved door.
"""
import argparse, gzip, json, re, socket, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

NMEA_RE = re.compile(r'^(\\[^\\]{1,200}\\)?[!$][A-Z]{2}VD[MO],[^\r\n]{5,200}$')
ZERO = {"http_batches": 0, "http_accepted": 0, "http_ignored": 0, "udp_lines": 0, "refused": 0,
        "posts": 0, "gzip": 0, "redirected": 0, "auth": [], "last": []}
STATS = json.loads(json.dumps(ZERO))
LOCK = threading.Lock()


def count(lines):
    ok = bad = 0
    for l in lines:
        t = str(l).strip()
        if not t:
            continue
        if NMEA_RE.match(t):
            ok += 1
            STATS["last"] = (STATS["last"] + [t])[-20:]
        else:
            bad += 1
    return ok, bad


class H(BaseHTTPRequestHandler):
    server_version = "fake-intake/1"

    def log_message(self, *a):
        pass

    def reply(self, code, obj, headers=None):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/stats":
            with LOCK:
                return self.reply(200, STATS)
        if u.path == "/reset":
            with LOCK:
                STATS.clear()
                STATS.update(json.loads(json.dumps(ZERO)))
            return self.reply(200, {"ok": True})
        if u.path.startswith("/api/ingest"):
            return self.reply(405, {"error": "POST the data here: AIS-catcher JSON or NMEA lines"})
        return self.reply(404, {"error": "unknown"})

    def do_POST(self):
        u = urlparse(self.path)
        with LOCK:
            STATS["posts"] += 1
        if u.path == "/api/ingest" and self.server.redirect_once:
            self.server.redirect_once = False
            with LOCK:
                STATS["redirected"] += 1
            q = ("?" + u.query) if u.query else ""
            return self.reply(308, {"moved": True}, {"Location": "/api/ingest2" + q})
        if u.path not in ("/api/ingest", "/api/ingest2"):
            return self.reply(404, {"error": "unknown"})
        auth = self.headers.get("Authorization", "")
        key = (parse_qs(u.query).get("key") or [""])[0]
        how = "query"
        m = re.match(r"^Bearer\s+(\S+)$", auth, re.I)
        if not key and m:
            key, how = m.group(1), "bearer"
        if key != self.server.key:
            with LOCK:
                STATS["refused"] += 1
            return self.reply(401, {"error": "unknown key"})
        n = int(self.headers.get("Content-Length") or 0)
        if n > 2_000_000:
            return self.reply(413, {"error": "batch too large: send at most 2 MB at a time"})
        raw = self.rfile.read(n)
        gz = "gzip" in (self.headers.get("Content-Encoding") or "").lower() or raw[:2] == b"\x1f\x8b"
        if gz:
            try:
                raw = gzip.decompress(raw)
            except Exception:
                return self.reply(400, {"error": "could not unzip"})
        text = raw.decode("utf8", "replace").strip()
        if text.startswith("{") or text.startswith("["):
            try:
                j = json.loads(text)
            except Exception:
                return self.reply(400, {"error": "bad json"})
            msgs = j if isinstance(j, list) else j.get("msgs") or [j]
            lines = []
            for mm in msgs:
                v = mm.get("nmea") if isinstance(mm, dict) else None
                lines += v if isinstance(v, list) else ([v] if isinstance(v, str) else [])
        else:
            lines = text.splitlines()
        with LOCK:
            ok, bad = count(lines[:20000])
            STATS["http_batches"] += 1
            STATS["http_accepted"] += ok
            STATS["http_ignored"] += bad
            STATS["gzip"] += 1 if gz else 0
            STATS["auth"] = (STATS["auth"] + [how])[-20:]
        return self.reply(200, {"ok": True, "station": "port:10200", "accepted": ok, "ignored": bad})


def udp_loop(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", port))
    while True:
        data, _ = s.recvfrom(65535)
        with LOCK:
            STATS["udp_lines"] += len([l for l in data.decode("utf8", "replace").splitlines() if l.strip()])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--http", type=int, default=18080)
    ap.add_argument("--udp", type=int, default=18081)
    ap.add_argument("--key", default="gw00000000000000000000000000000000")
    ap.add_argument("--redirect", action="store_true")
    a = ap.parse_args()
    threading.Thread(target=udp_loop, args=(a.udp,), daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", a.http), H)
    srv.key = a.key
    srv.redirect_once = a.redirect
    print(f"fake intake: http://127.0.0.1:{a.http}/api/ingest  udp 127.0.0.1:{a.udp}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
