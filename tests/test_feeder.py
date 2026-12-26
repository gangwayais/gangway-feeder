"""End-to-end tests of gangway_feeder.py against the fake intake (local only)."""
import os
import socket
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import (KEY, OTHER_KEY, VDM1, VDM2, VDO, TAGGED, JUNK, ProcTest,  # noqa: E402
                     send_udp, wait_for, free_port, PY, FEEDER)
import subprocess  # noqa: E402


class LineServer:
    """A tiny NMEA TCP server, like AIS-catcher's or rtl_ais's."""

    def __init__(self, lines):
        self.lines = lines
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.stop = threading.Event()
        self.connections = 0
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        self.sock.settimeout(0.2)
        while not self.stop.is_set():
            try:
                c, _ = self.sock.accept()
            except socket.timeout:
                continue
            self.connections += 1
            # Send in two chunks, the first cut in the middle of a line.
            data = ("\r\n".join(self.lines) + "\r\n").encode()
            c.sendall(data[:25])
            time.sleep(0.1)
            c.sendall(data[25:])
            while not self.stop.is_set():
                time.sleep(0.1)
            c.close()

    def close(self):
        self.stop.set()
        self.sock.close()


class NoKey(ProcTest):
    def check_refused(self, key, expect):
        self.start_intake()
        env = self.feeder_env(GANGWAY_KEY=key, GANGWAY_URL=self.intake_url())
        port = self.udp_port_of(env)
        stop = threading.Event()

        def pump():                      # keep feeding sentences the whole time
            while not stop.is_set():
                send_udp(port, [VDM1, VDM2])
                time.sleep(0.05)
        t = threading.Thread(target=pump, daemon=True)
        t.start()
        p = self.start_feeder(env)
        try:
            code = p.wait(timeout=10)
            time.sleep(1.0)              # give anything that might go out time to arrive
        finally:
            stop.set()
            t.join()
        self.assertNotEqual(code, 0)
        self.assertIn(expect, self.log_of(p))
        st = self.stats()
        self.assertEqual(st["posts"], 0)
        self.assertEqual(st["http_batches"], 0)
        self.assertEqual(st["udp_lines"], 0)
        self.assertEqual(st["refused"], 0)

    def test_no_key_sends_nothing(self):
        self.check_refused(None, "No station key. Get yours on https://gangwayais.com/stations/feed-us/ and set GANGWAY_KEY.")

    def test_empty_and_whitespace_key(self):
        self.check_refused("   ", "No station key.")

    def test_placeholder_key_refused(self):
        self.check_refused("your-key", "not a valid key")

    def test_almost_key_refused(self):
        self.check_refused("gw" + "0123456789ABCDEF" * 2, "not a valid key")


class Delivers(ProcTest):
    def test_udp_and_tcp_delivered_gzip_bearer_filtered(self):
        self.start_intake()
        srv = LineServer([VDM2, VDO, "junk line", TAGGED])
        self.addCleanup(srv.close)
        env = self.feeder_env(GANGWAY_KEY=KEY, GANGWAY_URL=self.intake_url(),
                              GANGWAY_TCP="127.0.0.1:%d" % srv.port)
        p = self.start_feeder(env)
        self.wait_listening(p)
        send_udp(self.udp_port_of(env), [VDM1, VDO] + JUNK + [VDM2])
        # UDP: VDM1, VDM2. TCP: VDM2, TAGGED. VDO twice and junk must not be sent.
        ok = wait_for(lambda: (self.stats()["http_accepted"] >= 4), 10)
        time.sleep(1.0)
        st = self.stats()
        log = self.log_of(p)
        self.assertTrue(ok, log)
        self.assertEqual(st["http_accepted"], 4, st)
        self.assertEqual(st["http_ignored"], 0, "junk reached the intake")
        self.assertEqual(st["gzip"], st["http_batches"])
        self.assertEqual(set(st["auth"]), {"bearer"})
        self.assertEqual(st["refused"], 0)
        self.assertEqual(st["udp_lines"], 0)
        self.assertFalse(any("VDO" in l for l in st["last"]), st["last"])
        self.assertIn(TAGGED, st["last"])
        self.assertIn("first batch accepted for station port:10200", log)
        self.assertIn("key gw\u2026cdef", log)
        self.assertNotIn(KEY, log)
        self.assertTrue(os.path.exists(env["GANGWAY_HEALTH_FILE"]))
        self.assertIsNone(p.poll())

    def test_send_own_when_asked(self):
        self.start_intake()
        env = self.feeder_env(GANGWAY_KEY=KEY, GANGWAY_URL=self.intake_url(), GANGWAY_SEND_OWN="true")
        p = self.start_feeder(env)
        self.wait_listening(p)
        send_udp(self.udp_port_of(env), [VDM1, VDO])
        self.assertTrue(wait_for(lambda: self.stats()["http_accepted"] >= 2, 10))
        self.assertIn(VDO, self.stats()["last"])

    def test_summary_line(self):
        self.start_intake()
        env = self.feeder_env(GANGWAY_KEY=KEY, GANGWAY_URL=self.intake_url(), GANGWAY_TEST_SUMMARY="1.5")
        p = self.start_feeder(env)
        self.wait_listening(p)
        send_udp(self.udp_port_of(env), [VDM1, VDM2])
        ok = wait_for(lambda: "sent 2 sentences in 1 batches, last reply ok" in self.log_of(p), 6)
        self.assertTrue(ok, self.log_of(p))

    def test_health_flag(self):
        env = self.feeder_env()
        r = subprocess.run([PY, FEEDER, "--health"], env=env)
        self.assertEqual(r.returncode, 1)
        open(env["GANGWAY_HEALTH_FILE"], "w").close()
        r = subprocess.run([PY, FEEDER, "--health"], env=env)
        self.assertEqual(r.returncode, 0)


class WrongKey(ProcTest):
    def test_401_keeps_running_with_hint(self):
        self.start_intake(key=OTHER_KEY)
        env = self.feeder_env(GANGWAY_KEY=KEY, GANGWAY_URL=self.intake_url(), GANGWAY_TEST_AUTH_BACKOFF="1")
        p = self.start_feeder(env)
        self.wait_listening(p)
        port = self.udp_port_of(env)
        send_udp(port, [VDM1])
        self.assertTrue(wait_for(lambda: self.stats()["refused"] >= 1, 10))
        time.sleep(1.5)
        send_udp(port, [VDM2])
        self.assertTrue(wait_for(lambda: self.stats()["refused"] >= 2, 10), "did not try again after backoff")
        self.assertIsNone(p.poll(), "feeder stopped after a refused key")
        log = self.log_of(p)
        self.assertIn("did not accept the station key gw\u2026cdef", log)
        self.assertIn("https://gangwayais.com/stations/feed-us/", log)
        self.assertEqual(self.stats()["http_batches"], 0)


class Redirect(ProcTest):
    def test_308_followed_with_body(self):
        self.start_intake(redirect=True)
        env = self.feeder_env(GANGWAY_KEY=KEY, GANGWAY_URL=self.intake_url())
        p = self.start_feeder(env)
        self.wait_listening(p)
        send_udp(self.udp_port_of(env), [VDM1, VDM2])
        self.assertTrue(wait_for(lambda: self.stats()["http_accepted"] >= 2, 10), self.log_of(p))
        st = self.stats()
        self.assertEqual(st["redirected"], 1)
        self.assertEqual(st["http_accepted"], 2)
        self.assertEqual(st["posts"], 2)              # the 308 answer + the repeated post
        self.assertIn("moved", self.log_of(p))
        # The next batch goes straight to the new address: one post, no redirect.
        send_udp(self.udp_port_of(env), [VDM1])
        self.assertTrue(wait_for(lambda: self.stats()["http_accepted"] >= 3, 10))
        self.assertEqual(self.stats()["posts"], 3)


class Outage(ProcTest):
    def test_old_lines_dropped_fresh_delivered(self):
        http_port = free_port()
        self.intake_http = http_port
        env = self.feeder_env(GANGWAY_KEY=KEY, GANGWAY_URL=self.intake_url(http_port),
                              GANGWAY_TEST_MAX_AGE="2")
        p = self.start_feeder(env)
        self.wait_listening(p)
        send_udp(self.udp_port_of(env), [VDM1])           # heard while the intake is down
        self.assertTrue(wait_for(lambda: "could not deliver" in self.log_of(p), 5), self.log_of(p))
        time.sleep(2.8)                                   # VDM1 is now too old
        self.start_intake(http_port=http_port)
        send_udp(self.udp_port_of(env), [VDM2])           # fresh
        self.assertTrue(wait_for(lambda: self.stats()["http_accepted"] >= 1, 10), self.log_of(p))
        time.sleep(1.0)
        st = self.stats()
        self.assertEqual(st["http_accepted"], 1, st)
        self.assertEqual(st["last"], [VDM2])
        self.assertIn("reached Gangway AIS again", self.log_of(p))
        self.assertIsNone(p.poll())

    def test_short_outage_lines_kept(self):
        http_port = free_port()
        self.intake_http = http_port
        env = self.feeder_env(GANGWAY_KEY=KEY, GANGWAY_URL=self.intake_url(http_port),
                              GANGWAY_TEST_MAX_AGE="20")
        p = self.start_feeder(env)
        self.wait_listening(p)
        send_udp(self.udp_port_of(env), [VDM1])
        self.assertTrue(wait_for(lambda: "could not deliver" in self.log_of(p), 5))
        self.start_intake(http_port=http_port)
        self.assertTrue(wait_for(lambda: self.stats()["http_accepted"] >= 1, 10))
        self.assertEqual(self.stats()["last"], [VDM1])


class Check(ProcTest):
    def run_check(self, key):
        self.start_intake()
        env = self.feeder_env(GANGWAY_KEY=key, GANGWAY_URL=self.intake_url())
        port = self.udp_port_of(env)
        p = self.start_feeder(env, ["--check", "--seconds", "2"])
        self.wait_listening(p)
        send_udp(port, [VDM1, VDM2, VDO, "junk"])
        code = p.wait(timeout=10)
        time.sleep(0.5)
        out = self.log_of(p)
        st = self.stats()
        self.assertEqual(code, 0, out)
        self.assertIn("Nothing is sent", out)
        self.assertIn("AIS sentences heard: 3 (other vessels 2, own vessel 1). Other lines ignored: 1.", out)
        self.assertEqual(st["posts"], 0)
        self.assertEqual(st["udp_lines"], 0)
        return out

    def test_check_with_key_sends_nothing(self):
        self.run_check(KEY)

    def test_check_without_key_sends_nothing(self):
        out = self.run_check(None)
        self.assertIn("Next: get your station key on https://gangwayais.com/stations/feed-us/", out)

    def test_check_nothing_heard(self):
        env = self.feeder_env(GANGWAY_KEY=KEY)
        p = self.start_feeder(env, ["--check", "--seconds", "0.5"])
        self.assertEqual(p.wait(timeout=10), 1)
        self.assertIn("No AIS sentences arrived", self.log_of(p))


class Settings(ProcTest):
    def test_config_file_and_env_override(self):
        self.start_intake()
        conf = os.path.join(self.tmp, "gangway-feeder.conf")
        udp = free_port(socket.SOCK_DGRAM)
        with open(conf, "w") as f:
            f.write("# test\nGANGWAY_KEY=%s\nGANGWAY_UDP_LISTEN=127.0.0.1:%d\nGANGWAY_URL=%s\n"
                    % (KEY, udp, self.intake_url()))
        env = self.feeder_env(GANGWAY_CONFIG=conf, GANGWAY_UDP_LISTEN=None)
        p = self.start_feeder(env)
        self.wait_listening(p)
        send_udp(udp, [VDM1])
        self.assertTrue(wait_for(lambda: self.stats()["http_accepted"] >= 1, 10), self.log_of(p))

    def test_host_must_not_be_an_address(self):
        env = self.feeder_env(GANGWAY_KEY=KEY, GANGWAY_HOST="10.1.2.3")
        p = self.start_feeder(env)
        self.assertEqual(p.wait(timeout=10), 2)
        self.assertIn("host name", self.log_of(p))


if __name__ == "__main__":
    unittest.main()
