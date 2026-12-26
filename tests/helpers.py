"""Shared helpers for the feeder tests. Everything runs on this computer only:
the feeder is pointed at tests/fake_intake.py, never at the real Gangway AIS server."""
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
FEEDER_DIR = os.path.dirname(HERE)
FEEDER = os.path.join(FEEDER_DIR, "gangway_feeder.py")
# A local stand-in for the intake (tests/fake_intake.py); GF_FAKE_INTAKE picks another.
FAKE_INTAKE = os.environ.get("GF_FAKE_INTAKE", os.path.join(HERE, "fake_intake.py"))
PY = sys.executable

KEY = "gw" + "0123456789abcdef" * 2
OTHER_KEY = "gw" + "fedcba9876543210" * 2

VDM1 = "!AIVDM,1,1,,A,13u?etPv2;0n:dDPwUM1U1Cb069D,0*23"
VDM2 = "!AIVDM,1,1,,B,15M67FC000G?ufbE`FepT@3n00Sa,0*5C"
VDO = "!AIVDO,1,1,,,B5NJ;PP005l4ot5Isbl03wsUkP06,0*76"
TAGGED = "\\s:2573485,c:1671620143*0B\\!AIVDM,1,1,,A,13u?etPv2;0n:dDPwUM1U1Cb069D,0*23"
JUNK = ["$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47",
        "hello there", "!AIVDM,abc", ""]


def free_port(kind=socket.SOCK_STREAM):
    s = socket.socket(socket.AF_INET, kind)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def send_udp(port, lines):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.sendto(("\r\n".join(lines) + "\r\n").encode(), ("127.0.0.1", port))
    s.close()


def wait_for(pred, timeout=10.0, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()


class ProcTest(unittest.TestCase):
    """Starts processes and always stops them, even when a test fails."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gf-test-")
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except OSError:
                    pass
            p.wait(timeout=5)
            for f in (p.stdout, p.stderr):
                if f:
                    f.close()
        subprocess.call(["rm", "-rf", self.tmp])

    # -- fake intake -----------------------------------------------------
    def start_intake(self, http_port=None, udp_port=None, key=KEY, redirect=False):
        http_port = http_port or free_port()
        udp_port = udp_port or free_port(socket.SOCK_DGRAM)
        cmd = [PY, FAKE_INTAKE, "--http", str(http_port), "--udp", str(udp_port), "--key", key]
        if redirect:
            cmd.append("--redirect")
        p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        self.procs.append(p)
        self.intake_http, self.intake_udp = http_port, udp_port
        ok = wait_for(lambda: self._try_stats(http_port) is not None, 10)
        self.assertTrue(ok, "fake intake did not start")
        return http_port, udp_port

    def _try_stats(self, port):
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/stats" % port, timeout=1) as r:
                return json.loads(r.read())
        except OSError:
            return None

    def stats(self):
        return self._try_stats(self.intake_http)

    def intake_url(self, port=None):
        return "http://127.0.0.1:%d/api/ingest" % (port or self.intake_http)

    # -- feeder -----------------------------------------------------------
    def feeder_env(self, **kw):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GANGWAY_")}
        env.update({
            "GANGWAY_CONFIG": "none",
            "GANGWAY_TEST_FAST": "1",
            "GANGWAY_INTERVAL": "0.3",
            "GANGWAY_HEALTH_FILE": os.path.join(self.tmp, "health.ok"),
            "GANGWAY_UDP_LISTEN": "127.0.0.1:%d" % free_port(socket.SOCK_DGRAM),
        })
        env.update({k: str(v) for k, v in kw.items() if v is not None})
        for k in [k for k, v in kw.items() if v is None]:
            env.pop(k, None)
        return env

    def start_feeder(self, env, args=()):
        log = open(os.path.join(self.tmp, "feeder-%d.log" % len(self.procs)), "w+")
        p = subprocess.Popen([PY, FEEDER] + list(args), env=env, stdout=log, stderr=subprocess.STDOUT,
                             start_new_session=True)
        p.logfile = log.name
        self.procs.append(p)
        log.close()
        return p

    def log_of(self, p):
        with open(p.logfile) as f:
            return f.read()

    def udp_port_of(self, env):
        return int(env["GANGWAY_UDP_LISTEN"].rsplit(":", 1)[1])

    def wait_listening(self, p, timeout=10):
        ok = wait_for(lambda: "started" in self.log_of(p) or "Listening" in self.log_of(p)
                      or p.poll() is not None, timeout)
        self.assertTrue(ok)
