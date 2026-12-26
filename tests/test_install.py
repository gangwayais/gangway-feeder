"""Tests of install.sh under a fake root (GF_ROOT) with stand-in system commands.
Nothing is installed on this computer and no system service is touched."""
import os
import stat
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from helpers import KEY, OTHER_KEY, FEEDER_DIR  # noqa: E402

INSTALL = os.path.join(FEEDER_DIR, "install.sh")
def read(p):
    with open(p) as f:
        return f.read()


BASH = os.environ.get("GF_TEST_BASH", "/bin/bash")   # macOS bash 3.2 on purpose: oldest we meet

STUB = """#!/bin/sh
echo "$(basename "$0") $*" >> "{log}"
case "$(basename "$0")" in
  id)      [ -f "{state}/user" ] || exit 1 ;;
  useradd) touch "{state}/user" ;;
  userdel) rm -f "{state}/user" ;;
esac
exit 0
"""


class Install(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="gf-install-")
        self.root = os.path.join(self.base, "root")
        self.stubs = os.path.join(self.base, "stubs")
        self.state = os.path.join(self.base, "state")
        self.calls = os.path.join(self.base, "calls.log")
        for d in (self.root, self.stubs, self.state):
            os.makedirs(d)
        for name in ("systemctl", "journalctl", "useradd", "userdel", "id", "curl"):
            p = os.path.join(self.stubs, name)
            with open(p, "w") as f:
                f.write(STUB.format(log=self.calls, state=self.state))
            os.chmod(p, 0o755)

    def tearDown(self):
        subprocess.call(["rm", "-rf", self.base])

    def run_install(self, *args, key=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GANGWAY_", "GF_"))}
        env.update({
            "GF_ROOT": self.root, "GF_NO_TTY": "1",
            "GF_SYSTEMCTL": os.path.join(self.stubs, "systemctl"),
            "GF_JOURNALCTL": os.path.join(self.stubs, "journalctl"),
            "GF_USERADD": os.path.join(self.stubs, "useradd"),
            "GF_USERDEL": os.path.join(self.stubs, "userdel"),
            "GF_ID": os.path.join(self.stubs, "id"),
            "GF_CURL": os.path.join(self.stubs, "curl"),
            "GF_PYTHON": sys.executable,
        })
        if key is not None:
            env["GANGWAY_KEY"] = key
        return subprocess.run([BASH, INSTALL] + list(args), env=env, capture_output=True, text=True,
                              timeout=60, start_new_session=True)

    def path(self, p):
        return os.path.join(self.root, p.lstrip("/"))

    def files(self):
        out = []
        for d, _, fs in os.walk(self.root):
            out += [os.path.relpath(os.path.join(d, f), self.root) for f in fs]
        return sorted(out)

    def calls_text(self):
        return read(self.calls) if os.path.exists(self.calls) else ""

    def conf(self):
        return dict(l.split("=", 1) for l in read(self.path("/etc/gangway-feeder.conf")).splitlines()
                    if l and not l.startswith("#"))

    # -------------------------------------------------------------------
    def test_refuses_without_key_and_writes_nothing(self):
        r = self.run_install()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("No station key", r.stderr)
        self.assertIn("https://gangwayais.com/stations/feed-us/", r.stderr)
        self.assertEqual(self.files(), [])
        self.assertNotIn("useradd", self.calls_text())
        self.assertNotIn("systemctl", self.calls_text())

    def test_refuses_placeholder_key(self):
        for bad in ("your-key", "gw123", " "):
            r = self.run_install("--key", bad)
            self.assertNotEqual(r.returncode, 0, bad)
            self.assertEqual(self.files(), [], bad)

    def test_install_rerun_uninstall(self):
        r = self.run_install("--key", KEY)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.files(), ["etc/gangway-feeder.conf", "etc/systemd/system/gangway-feeder.service",
                                        "opt/gangway-feeder/gangway_feeder.py"])
        # Program is the one from this folder.
        self.assertEqual(read(self.path("/opt/gangway-feeder/gangway_feeder.py")),
                         read(os.path.join(FEEDER_DIR, "gangway_feeder.py")))
        # Settings: root only, key inside, defaults.
        mode = stat.S_IMODE(os.stat(self.path("/etc/gangway-feeder.conf")).st_mode)
        self.assertEqual(mode, 0o600)
        c = self.conf()
        self.assertEqual(c["GANGWAY_KEY"], KEY)
        self.assertEqual(c["GANGWAY_UDP_LISTEN"], "10110")
        self.assertEqual(c["GANGWAY_SEND_OWN"], "false")
        # Service: hardened, restarts, no key inside.
        unit = read(self.path("/etc/systemd/system/gangway-feeder.service"))
        for line in ("User=gangway-feeder", "NoNewPrivileges=yes", "ProtectSystem=strict", "PrivateTmp=yes",
                     "PrivateDevices=yes", "Restart=always", "EnvironmentFile=/etc/gangway-feeder.conf",
                     "CapabilityBoundingSet=", "RestartPreventExitStatus=2"):
            self.assertIn(line, unit)
        self.assertNotIn(KEY, unit)
        calls = self.calls_text()
        self.assertIn("useradd --system", calls)
        self.assertIn("systemctl daemon-reload", calls)
        self.assertIn("systemctl enable gangway-feeder", calls)
        self.assertIn("systemctl restart gangway-feeder", calls)
        self.assertIn("-u localhost 10110", r.stdout)
        self.assertNotIn(KEY, r.stdout + r.stderr)
        self.assertNotIn("curl", calls)                   # copied from the checkout, not downloaded

        # Re-run: no key given, program updated, settings kept, new value applied, user not added again.
        with open(self.path("/opt/gangway-feeder/gangway_feeder.py"), "w") as f:
            f.write("old version\n")
        open(self.calls, "w").close()
        r = self.run_install("--tcp", "localhost:10111")
        self.assertEqual(r.returncode, 0, r.stderr)
        c = self.conf()
        self.assertEqual(c["GANGWAY_KEY"], KEY)
        self.assertEqual(c["GANGWAY_TCP"], "localhost:10111")
        self.assertEqual(c["GANGWAY_UDP_LISTEN"], "10110")
        self.assertIn("VERSION = ", read(self.path("/opt/gangway-feeder/gangway_feeder.py")))
        self.assertNotIn("useradd", self.calls_text())
        self.assertIn("systemctl restart gangway-feeder", self.calls_text())

        # Re-run with a new key from the environment replaces it.
        r = self.run_install(key=OTHER_KEY)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.conf()["GANGWAY_KEY"], OTHER_KEY)
        self.assertEqual(self.conf()["GANGWAY_TCP"], "localhost:10111")

        # A wrong key on a re-run changes nothing.
        r = self.run_install("--key", "your-key")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.conf()["GANGWAY_KEY"], OTHER_KEY)

        # Status.
        r = self.run_install("--status")
        self.assertEqual(r.returncode, 0)
        self.assertIn("systemctl status gangway-feeder", self.calls_text())
        self.assertIn("journalctl -u gangway-feeder", self.calls_text())

        # Uninstall removes everything.
        r = self.run_install("--uninstall")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.files(), [])
        self.assertFalse(os.path.exists(self.path("/opt/gangway-feeder")))
        self.assertIn("systemctl disable --now gangway-feeder", self.calls_text())
        self.assertIn("userdel gangway-feeder", self.calls_text())

    def test_serial_unit(self):
        r = self.run_install("--key", KEY, "--serial", "/dev/ttyACM0", "--udp", "off")
        self.assertEqual(r.returncode, 0, r.stderr)
        unit = read(self.path("/etc/systemd/system/gangway-feeder.service"))
        self.assertIn("SupplementaryGroups=dialout", unit)
        self.assertIn("DeviceAllow=/dev/ttyACM0 rw", unit)
        self.assertNotIn("PrivateDevices=yes", unit)
        self.assertEqual(self.conf()["GANGWAY_SERIAL"], "/dev/ttyACM0")
        self.assertEqual(self.conf()["GANGWAY_UDP_LISTEN"], "off")
        self.assertIn("/dev/ttyACM0", r.stdout)

    def test_download_path_when_piped(self):
        # Run the script from standard input, as "curl ... | sudo bash" does: it must download.
        env_script = read(INSTALL)
        curl = os.path.join(self.stubs, "curl")
        with open(curl, "w") as f:
            f.write('#!/bin/sh\necho "curl $*" >> "%s"\nwhile [ $# -gt 0 ]; do [ "$1" = "-o" ] && cp "%s" "$2"; shift; done\n'
                    % (self.calls, os.path.join(FEEDER_DIR, "gangway_feeder.py")))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GANGWAY_", "GF_"))}
        env.update({"GF_ROOT": self.root, "GF_NO_TTY": "1", "GF_PYTHON": sys.executable,
                    "GF_SYSTEMCTL": os.path.join(self.stubs, "systemctl"),
                    "GF_USERADD": os.path.join(self.stubs, "useradd"),
                    "GF_ID": os.path.join(self.stubs, "id"), "GF_CURL": curl, "GANGWAY_KEY": KEY})
        r = subprocess.run([BASH], input=env_script, env=env, capture_output=True, text=True,
                           timeout=60, cwd=self.base)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("raw.githubusercontent.com/gangwayais/gangway-feeder/main/gangway_feeder.py",
                      self.calls_text())
        self.assertTrue(os.path.exists(self.path("/opt/gangway-feeder/gangway_feeder.py")))

    def test_damaged_download_changes_nothing(self):
        curl = os.path.join(self.stubs, "curl")
        with open(curl, "w") as f:
            f.write('#!/bin/sh\nwhile [ $# -gt 0 ]; do [ "$1" = "-o" ] && echo "<html>404</html>" > "$2"; shift; done\n')
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GANGWAY_", "GF_"))}
        env.update({"GF_ROOT": self.root, "GF_NO_TTY": "1", "GF_PYTHON": sys.executable,
                    "GF_SYSTEMCTL": os.path.join(self.stubs, "systemctl"), "GF_CURL": curl,
                    "GF_USERADD": os.path.join(self.stubs, "useradd"),
                    "GF_ID": os.path.join(self.stubs, "id"), "GANGWAY_KEY": KEY})
        r = subprocess.run([BASH], input=read(INSTALL), env=env, capture_output=True, text=True,
                           timeout=60, cwd=self.base)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.files(), [])


if __name__ == "__main__":
    unittest.main()
