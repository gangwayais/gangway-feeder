"""Small unit tests of the feeder's parts (no network)."""
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import gangway_feeder as gf  # noqa: E402
from helpers import KEY, VDM1, VDM2, VDO, TAGGED, JUNK  # noqa: E402


class Units(unittest.TestCase):
    def test_key_rules(self):
        self.assertIsNone(gf.key_problem(KEY))
        self.assertEqual(gf.key_problem(""), gf.NO_KEY_MESSAGE)
        self.assertEqual(gf.key_problem("  "), gf.NO_KEY_MESSAGE)
        for bad in ("your-key", "gw123", KEY.upper(), KEY + "0", "xx" + KEY[2:]):
            self.assertIsNotNone(gf.key_problem(bad), bad)
        self.assertEqual(gf.mask_key(KEY), "gw\u2026cdef")

    def test_filter(self):
        ib = gf.Inbox(send_own=False)
        ib.feed_text("\r\n".join([VDM1, VDO, TAGGED] + JUNK + [VDM2, "!BSVDM,1,1,,A,13u?etPv2;0n,0*00"]), "t")
        sent = [l for _, l in ib.take()]
        self.assertEqual(sent, [VDM1, TAGGED, VDM2, "!BSVDM,1,1,,A,13u?etPv2;0n,0*00"])
        self.assertEqual((ib.vdm, ib.vdo, ib.heard), (4, 1, 5))

    def test_expire_and_put_back(self):
        ib = gf.Inbox(send_own=False)
        ib.feed_text(VDM1, "t")
        items = ib.take()
        ib.put_back(items)
        self.assertEqual(len(ib), 1)
        ib.expire(0.0)
        time.sleep(0.01)
        ib.expire(0.0)
        self.assertEqual(len(ib), 0)

    def test_memory_cap(self):
        ib = gf.Inbox(send_own=False, max_lines=10)
        ib.feed_text("\n".join([VDM1] * 25), "t")
        self.assertEqual(len(ib), 10)

    def test_batch_limits(self):
        ib = gf.Inbox(send_own=False)
        ib.feed_text("\n".join([VDM1] * 25000), "t")
        self.assertEqual(len(ib.take()), gf.MAX_BATCH_LINES)
        self.assertEqual(len(ib.take(max_bytes=1000)), 1000 // (len(VDM1) + 1))

    def test_splitter(self):
        s = gf.LineSplitter()
        self.assertEqual(s.push(b"!AIVDM,1,1"), b"")
        self.assertEqual(s.push(b",,A,x\r\n!AI"), b"!AIVDM,1,1,,A,x\r")
        self.assertEqual(s.buf, b"!AI")

    def test_hostport(self):
        self.assertEqual(gf.parse_hostport("10110", "0.0.0.0"), ("0.0.0.0", 10110))
        self.assertEqual(gf.parse_hostport("localhost:10110", "x"), ("localhost", 10110))
        self.assertEqual(gf.parse_hostport("[::1]:10110", "x"), ("::1", 10110))
        with self.assertRaises(ValueError):
            gf.parse_hostport("nope", "x")

    def test_default_url_is_host_name(self):
        s = gf.Settings({"GANGWAY_CONFIG": "none"})
        self.assertEqual(s.url, "https://ais.gangway.app/api/ingest")
        self.assertEqual(s.interval, 30)
        self.assertFalse(s.send_own)
        s = gf.Settings({"GANGWAY_CONFIG": "none", "GANGWAY_INTERVAL": "1"})
        self.assertEqual(s.interval, 5)          # clamped to 5..120 outside tests
        s = gf.Settings({"GANGWAY_CONFIG": "none", "GANGWAY_INTERVAL": "999"})
        self.assertEqual(s.interval, 120)
        s = gf.Settings({"GANGWAY_CONFIG": "none", "GANGWAY_HOST": "staging.example.org"})
        self.assertEqual(s.url, "https://staging.example.org/api/ingest")

    def test_tls_context_borrows_system_authorities(self):
        import ssl
        import tempfile
        real = ssl.create_default_context

        def empty_context(*a, **k):      # a Python that ships with no certificate authorities
            return EmptyStore(real(*a, **k))

        class EmptyStore:
            def __init__(self, ctx):
                self.ctx, self.loaded = ctx, []

            def cert_store_stats(self):
                return {"x509_ca": len(self.loaded)}

            def load_verify_locations(self, cafile=None):
                if not os.path.isfile(cafile):
                    raise OSError("missing")
                self.loaded.append(cafile)

        with tempfile.TemporaryDirectory() as d:
            bundle = os.path.join(d, "cert.pem")
            with open(bundle, "w") as f:
                f.write("x")
            saved = sys.modules.get("certifi")
            sys.modules["certifi"] = None    # as on a system without certifi
            ssl.create_default_context = empty_context
            try:
                ctx = gf.tls_context(ca_files=(os.path.join(d, "missing.pem"), bundle))
            finally:
                ssl.create_default_context = real
                if saved is None:
                    sys.modules.pop("certifi", None)
                else:
                    sys.modules["certifi"] = saved
        self.assertEqual(ctx.loaded[-1], bundle)
        self.assertTrue(ctx.cert_store_stats()["x509_ca"])

    def test_tls_context_keeps_python_own_list(self):
        ctx = gf.tls_context(ca_files=())
        self.assertEqual(ctx.verify_mode, __import__("ssl").CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)


if __name__ == "__main__":
    unittest.main()
