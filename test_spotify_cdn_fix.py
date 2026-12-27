#!/usr/bin/env python3
"""Unit tests for spotify_cdn_fix (stdlib only)."""

from __future__ import annotations

import os
import socket
import ssl
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import spotify_cdn_fix as m  # noqa: E402


class HelpersTest(unittest.TestCase):
    def test_cert_covers_host(self):
        cert = {"subjectAltName": (("DNS", "*.scdn.co"), ("DNS", "open.spotify.com"))}
        self.assertTrue(m.cert_covers_host(cert, "i.scdn.co"))
        self.assertTrue(m.cert_covers_host(cert, "mosaic.scdn.co"))
        self.assertFalse(m.cert_covers_host(cert, "a.b.scdn.co"))
        self.assertFalse(m.cert_covers_host(cert, "scdn.co"))
        self.assertFalse(m.cert_covers_host(cert, "i.scdn.co.evil.com"))
        self.assertFalse(m.cert_covers_host(None, "i.scdn.co"))

    def test_build_upstream_request(self):
        head = (
            "GET /image/abc HTTP/1.1\r\n"
            "Host: i.scdn.co\r\n"
            "User-Agent: Spotify/1.0\r\n"
            "Connection: keep-alive\r\n"
            "Proxy-Connection: keep-alive\r\n"
        ).encode("iso-8859-1")
        out = m.build_upstream_request(head).decode("iso-8859-1")
        self.assertIn("GET /image/abc HTTP/1.1", out)
        self.assertIn("Host: i.scdn.co", out)
        self.assertIn("Connection: close", out)
        self.assertIn("User-Agent: Spotify/1.0", out)
        self.assertNotIn("Proxy-Connection", out)
        self.assertEqual(out.count("Host:"), 1)
        with self.assertRaises(ValueError):
            m.build_upstream_request(b"PRI * HTTP/2.0\r\n\r\n")

    @unittest.skipIf(os.name == "nt", "POSIX only")
    def test_flush_desktop_caches(self):
        with mock.patch.object(m.shutil, "which", side_effect=lambda t: f"/usr/bin/{t}" if t == "pkill" else None), \
             mock.patch.object(m.subprocess, "run") as run:
            m.flush_desktop_caches()
        run.assert_called_once()
        self.assertEqual(run.call_args[0][0], ["/usr/bin/pkill", "-x", "gvfsd-http"])

    @unittest.skipIf(os.name == "nt", "POSIX only")
    def test_daemon_running_permission_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            m.pid_path(state).write_text("12345", encoding="utf-8")
            with mock.patch("os.kill", side_effect=PermissionError):
                self.assertEqual(m.daemon_running(state), 12345)
            with mock.patch("os.kill", side_effect=ProcessLookupError):
                self.assertIsNone(m.daemon_running(state))

    def test_verify_upstream_retries(self):
        fail = m.ProbeResult("1.2.3.4", "mosaic.scdn.co", False, tcp=True, error="TimeoutError")
        good = m.ProbeResult("1.2.3.4", "mosaic.scdn.co", True, tcp=True, tls=True, cert_ok=True, status=200)
        with mock.patch.object(m, "probe_ip", side_effect=[fail, good]) as probe, \
             mock.patch.object(m.time, "sleep"):
            result = m.verify_upstream("1.2.3.4", "mosaic.scdn.co", attempts=3)
        self.assertTrue(result.ok)
        self.assertEqual(probe.call_count, 2)

    @unittest.skipIf(os.name == "nt", "POSIX only")
    def test_desktop_home_under_sudo(self):
        with mock.patch.dict(os.environ, {"SUDO_USER": "root"}):
            self.assertEqual(m.desktop_home(), Path.home())
        import pwd
        user = pwd.getpwuid(os.getuid()).pw_name
        with mock.patch.dict(os.environ, {"SUDO_USER": user}):
            self.assertEqual(m.desktop_home(), Path(pwd.getpwnam(user).pw_dir))

    @unittest.skipIf(os.name == "nt", "POSIX only")
    def test_default_state_dir_under_sudo(self):
        with mock.patch.dict(os.environ, {"SUDO_USER": "kranks", "XDG_DATA_HOME": "/root/.local/share"}), \
             mock.patch.object(m, "is_root", return_value=True), \
             mock.patch.object(m, "desktop_home", return_value=Path("/home/kranks")), \
             mock.patch("pathlib.Path.exists", return_value=False):
            self.assertEqual(m.default_state_dir(), Path("/home/kranks/.local/share/spotify-cdn-fix"))

    def test_check_privileges(self):
        path = Path("/etc/hosts")
        with mock.patch.object(m, "is_root", return_value=True), \
             mock.patch("os.access", return_value=False):
            m.check_privileges(path, 443)  # root can write /etc/hosts and bind 443
        with mock.patch.object(m, "is_root", return_value=False), \
             mock.patch("os.access", return_value=True):
            m.check_privileges(path, 8080)
            with self.assertRaises(SystemExit):
                m.check_privileges(path, 443)
        with mock.patch.object(m, "is_root", return_value=False), \
             mock.patch("os.access", return_value=False):
            with self.assertRaises(SystemExit):
                m.check_privileges(path, 8080)

    def test_hosts_management(self):
        text = (
            "127.0.0.1 localhost\n"
            "199.232.174.248 i.scdn.co # old manual entry\n"
            "# >>> spotify-cdn-fix >>>\n"
            "127.0.0.1 i.scdn.co\n"
            "# <<< spotify-cdn-fix <<<\n"
            "127.0.0.1 mysite.local\n"
        )
        self.assertTrue(m.has_managed_block(text))
        self.assertTrue(m.has_target_entry(text))
        stripped = m.strip_target_entries(text)
        self.assertEqual(stripped, "127.0.0.1 localhost\n127.0.0.1 mysite.local")
        self.assertFalse(m.has_target_entry(stripped))


class DiagnosisTest(unittest.TestCase):
    def make_result(self, ip: str, sni: str, ok: bool) -> m.ProbeResult:
        return m.ProbeResult(ip, sni, ok, tcp=True, tls=ok, cert_ok=ok, status=200 if ok else None)

    def test_ok(self):
        with mock.patch.object(m, "resolve_ipv4", return_value=["2.16.56.53"]), \
             mock.patch.object(m, "probe_many", return_value=[self.make_result("2.16.56.53", m.TARGET_HOST, True)]):
            diag = m.diagnose()
        self.assertEqual(diag.mode, "ok")

    def test_ip_blocked(self):
        def fake_probe(ips, sni, timeout):
            return [self.make_result(ip, sni, ip == "146.75.118.248") for ip in ips]

        with mock.patch.object(m, "resolve_ipv4", return_value=["2.16.56.53"]), \
             mock.patch.object(m, "candidate_fastly_ips", return_value=["146.75.118.248"]), \
             mock.patch.object(m, "probe_many", side_effect=fake_probe):
            diag = m.diagnose()
        self.assertEqual(diag.mode, "ip_blocked")
        self.assertEqual(diag.working_ip, "146.75.118.248")
        self.assertEqual(diag.bypass_sni, m.ALLOWED_SNIS[0])

    def test_sni_blocked(self):
        def sni_probe(ips, sni, timeout):
            ok = sni == m.ALLOWED_SNIS[0]
            return [self.make_result(ip, sni, ok) for ip in ips]

        with mock.patch.object(m, "resolve_ipv4", return_value=["2.16.56.53"]), \
             mock.patch.object(m, "candidate_fastly_ips", return_value=["146.75.118.248"]), \
             mock.patch.object(m, "probe_many", side_effect=sni_probe):
            diag = m.diagnose()
        self.assertEqual(diag.mode, "sni_blocked")
        self.assertEqual(diag.working_ip, "146.75.118.248")
        self.assertEqual(diag.bypass_sni, m.ALLOWED_SNIS[0])

    def test_unreachable(self):
        with mock.patch.object(m, "resolve_ipv4", return_value=["2.16.56.53"]), \
             mock.patch.object(m, "candidate_fastly_ips", return_value=["146.75.118.248"]), \
             mock.patch.object(m, "probe_many", return_value=[self.make_result("1.1.1.1", "sni", False)]):
            diag = m.diagnose()
        self.assertEqual(diag.mode, "unreachable")


@unittest.skipUnless(os.environ.get("SPOTIFY_CDN_FIX_LIVE"), "set SPOTIFY_CDN_FIX_LIVE=1 for live proxy test")
class LiveProxyTest(unittest.TestCase):
    def test_proxy_serves_cover(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            m.write_config(state, {
                "upstream_ip": m.FALLBACK_FASTLY_IPS[0],
                "upstream_sni": m.ALLOWED_SNIS[0],
                "port": port,
                "address": m.PROXY_ADDRESS,
                "target_host": m.TARGET_HOST,
            })
            m.generate_certs(state)
            m.start_daemon(state)
            ctx = ssl.create_default_context(cafile=str(state / "ca.crt"))
            ctx.set_alpn_protocols(["http/1.1"])
            try:
                import time as _time
                deadline = _time.monotonic() + 5
                ready = False
                while _time.monotonic() < deadline:
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=1) as raw:
                            with ctx.wrap_socket(raw, server_hostname=m.TARGET_HOST) as sock:
                                sock.sendall(m.head_request())
                                ready = b"200 OK" in sock.recv(512)
                        if ready:
                            break
                    except OSError:
                        _time.sleep(0.15)
                self.assertTrue(ready)
                with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
                    with ctx.wrap_socket(raw, server_hostname=m.TARGET_HOST) as sock:
                        sock.sendall(f"GET /image/{m.TEST_IMAGE} HTTP/1.1\r\n"
                                     f"Host: {m.TARGET_HOST}\r\nConnection: close\r\n\r\n".encode())
                        data = b""
                        while True:
                            chunk = sock.recv(65536)
                            if not chunk:
                                break
                            data += chunk
                header, _, body = data.partition(b"\r\n\r\n")
                self.assertIn(b"200 OK", header)
                self.assertTrue(body.startswith(b"\xff\xd8\xff"))
            finally:
                m.stop_daemon(state)


if __name__ == "__main__":
    unittest.main()
