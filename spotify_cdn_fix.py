#!/usr/bin/env python3
"""Fix missing Spotify cover art by working around i.scdn.co CDN blocking.

Two failure modes are supported:

* IP-level blocking: i.scdn.co resolves to an unreachable CDN IP. Pointing it
  at Spotify's Fastly CDN in the hosts file is enough.
* TLS SNI-level blocking (current DPI behaviour): the TLS handshake to
  i.scdn.co hangs on every IP because the DPI inspects the SNI. A hosts entry
  cannot help here, so a local TLS proxy is used: it serves i.scdn.co with a
  locally generated certificate and fetches the images from Fastly using an
  allowed SNI (e.g. mosaic.scdn.co).

No third-party Python dependencies. Linux, macOS and Windows are supported.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import select
import shutil
import signal
import socket
import ssl
import subprocess
import sys

if os.name != "nt":
    import pwd
import threading
import time
from dataclasses import dataclass
from pathlib import Path

BLOCK_BEGIN = "# >>> spotify-cdn-fix >>>"
BLOCK_END = "# <<< spotify-cdn-fix <<<"
TARGET_HOST = "i.scdn.co"
PROXY_ADDRESS = "127.0.0.1"
DEFAULT_PROXY_PORT = 443
FASTLY_DNS_HOSTS = ("mosaic.scdn.co", "image-cdn-fa.spotifycdn.com")
ALLOWED_SNIS = ("mosaic.scdn.co", "image-cdn-fa.spotifycdn.com")
FALLBACK_FASTLY_IPS = (
    "146.75.118.248",
    "146.75.118.250",
    "199.232.174.248",
    "199.232.174.250",
)
TEST_IMAGE = "ab67616d0000b273c9a81fd67e569655c7193a38"
CA_NAME = "spotify-cdn-fix Local CA"
CA_BASENAME = "spotify-cdn-fix-ca"
CONFIG_FILE = "proxy.json"
PID_FILE = "proxy.pid"
LOG_FILE = "proxy.log"
_log_path = Path(os.devnull)
_daemons: dict[Path, subprocess.Popen] = {}


@dataclass(frozen=True)
class ProbeResult:
    ip: str
    sni: str
    ok: bool
    tcp: bool = False
    tls: bool = False
    cert_ok: bool = False
    status: int | None = None
    error: str | None = None


@dataclass(frozen=True)
class Diagnosis:
    mode: str  # "ok", "ip_blocked", "sni_blocked", "unreachable"
    system_ips: list[str]
    direct: list[ProbeResult]
    working_ip: str | None = None
    bypass_sni: str | None = None
    bypass: list[ProbeResult] | None = None


def default_hosts_path() -> Path:
    if os.name == "nt":
        root = os.environ.get("SystemRoot", r"C:\Windows")
        return Path(root) / "System32" / "drivers" / "etc" / "hosts"
    return Path("/etc/hosts")


def default_state_dir() -> Path:
    home = desktop_home()
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
    elif sys.platform == "darwin":
        base = home / "Library" / "Application Support"
    else:
        xdg = os.environ.get("XDG_DATA_HOME") if not os.environ.get("SUDO_USER") else None
        base = Path(xdg) if xdg else home / ".local" / "share"
    preferred = base / "spotify-cdn-fix"
    # Migrate older installations that stored state under /root when run with sudo.
    if os.name != "nt" and os.environ.get("SUDO_USER") and is_root():
        legacy = Path("/root/.local/share/spotify-cdn-fix")
        if (legacy / CONFIG_FILE).exists() and not (preferred / CONFIG_FILE).exists():
            return legacy
    return preferred


def resolve_ipv4(host: str) -> list[str]:
    result: list[str] = []
    try:
        for info in socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM):
            ip = info[4][0]
            if ip not in result:
                result.append(ip)
    except OSError:
        pass
    return result


def cert_covers_host(cert: dict | None, host: str) -> bool:
    """Check the certificate's DNS SANs against host (supports wildcard SANs)."""
    if not cert:
        return False
    host = host.lower().rstrip(".")
    for name_type, value in cert.get("subjectAltName", ()):
        if name_type != "DNS":
            continue
        pattern = value.lower().rstrip(".")
        if pattern == host:
            return True
        if pattern.startswith("*."):
            suffix = pattern[1:]  # ".scdn.co"
            if host.endswith(suffix) and "." not in host[: -len(suffix)]:
                return True
    return False


def head_request(host: str = TARGET_HOST) -> bytes:
    return (
        f"HEAD /image/{TEST_IMAGE} HTTP/1.1\r\n"
        f"Host: {host}\r\n"
        "User-Agent: spotify-cdn-fix\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")


def probe_ip(ip: str, sni: str = TARGET_HOST, timeout: float = 4.0) -> ProbeResult:
    """Return True if ip serves i.scdn.co album art via the given SNI."""
    tcp = False
    tls = False
    cert_ok = False
    try:
        with socket.create_connection((ip, 443), timeout=timeout) as raw:
            tcp = True
            context = ssl.create_default_context()
            context.set_alpn_protocols(["http/1.1"])
            with context.wrap_socket(raw, server_hostname=sni) as sock:
                tls = True
                sock.settimeout(timeout)
                cert_ok = cert_covers_host(sock.getpeercert(), TARGET_HOST)
                sock.sendall(head_request())
                response = sock.recv(512)
        first_line = response.split(b"\r\n", 1)[0].decode("ascii", "replace")
        parts = first_line.split()
        status = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else None
        ok = status == 200 and cert_ok
        return ProbeResult(ip, sni, ok, tcp, tls, cert_ok, status)
    except (OSError, ValueError) as exc:
        return ProbeResult(ip, sni, False, tcp, tls, cert_ok, None, type(exc).__name__)


def probe_many(ips: list[str], sni: str = TARGET_HOST, timeout: float = 4.0) -> list[ProbeResult]:
    if not ips:
        return []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(ips))) as pool:
        return list(pool.map(lambda ip: probe_ip(ip, sni, timeout), ips))


def verify_upstream(ip: str, sni: str, timeout: float = 4.0, attempts: int = 3) -> ProbeResult:
    """Probe an upstream IP with retries (DPI/network failures can be transient)."""
    result = probe_ip(ip, sni, timeout)
    for attempt in range(1, attempts):
        if result.ok:
            return result
        time.sleep(0.4 * attempt)
        result = probe_ip(ip, sni, timeout)
    return result


def candidate_fastly_ips() -> list[str]:
    candidates: list[str] = []
    for host in FASTLY_DNS_HOSTS:
        for ip in resolve_ipv4(host):
            if ip not in candidates:
                candidates.append(ip)
    for ip in FALLBACK_FASTLY_IPS:
        if ip not in candidates:
            candidates.append(ip)
    return candidates


def diagnose(timeout: float = 4.0) -> Diagnosis:
    system_ips = resolve_ipv4(TARGET_HOST)
    direct = probe_many(system_ips, TARGET_HOST, timeout)
    if any(r.ok for r in direct):
        return Diagnosis("ok", system_ips, direct)

    candidates = candidate_fastly_ips()
    for sni in ALLOWED_SNIS:
        bypass = probe_many(candidates, sni, timeout)
        working = [r.ip for r in bypass if r.ok]
        if not working:
            continue
        # Same IPs with the blocked SNI tell us whether the filter is IP- or SNI-based.
        with_target_sni = probe_many(working, TARGET_HOST, timeout)
        mode = "sni_blocked" if not any(r.ok for r in with_target_sni) else "ip_blocked"
        return Diagnosis(mode, system_ips, direct, working[0], sni, bypass)
    return Diagnosis("unreachable", system_ips, direct)


def strip_target_entries(text: str) -> str:
    """Remove managed block and any existing i.scdn.co mappings."""
    out: list[str] = []
    in_block = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == BLOCK_BEGIN:
            in_block = True
            continue
        if in_block:
            if stripped == BLOCK_END:
                in_block = False
            continue
        code = line.split("#", 1)[0].strip()
        fields = code.split()
        if len(fields) >= 2 and TARGET_HOST in (name.lower() for name in fields[1:]):
            continue
        out.append(line)
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out)


def has_managed_block(text: str) -> bool:
    return BLOCK_BEGIN in text and BLOCK_END in text


def has_target_entry(text: str) -> bool:
    if has_managed_block(text):
        return True
    for line in text.splitlines():
        code = line.split("#", 1)[0].strip()
        fields = code.split()
        if len(fields) >= 2 and TARGET_HOST in (name.lower() for name in fields[1:]):
            return True
    return False


def read_hosts(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="surrogateescape")


def backup_hosts(path: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.bak-{stamp}")
    counter = 1
    while backup.exists():
        backup = path.with_name(f"{path.name}.bak-{stamp}-{counter}")
        counter += 1
    shutil.copy2(path, backup)
    return backup


def write_hosts(path: Path, text: str) -> None:
    if text and not text.endswith("\n"):
        text += "\n"
    try:
        path.write_text(text, encoding="utf-8", errors="surrogateescape")
    except PermissionError:
        if os.name == "nt":
            print("Permission denied. Run from an Administrator terminal.", file=sys.stderr)
        else:
            print(f"Permission denied writing {path}. Run with sudo.", file=sys.stderr)
        raise SystemExit(1)


def flush_dns() -> None:
    def run(cmd: list[str]) -> None:
        try:
            subprocess.run(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    if os.name == "nt":
        run(["ipconfig", "/flushdns"])
    elif sys.platform == "darwin":
        run(["dscacheutil", "-flushcache"])
        run(["killall", "-HUP", "mDNSResponder"])
    else:
        for cmd in (
            ["resolvectl", "flush-caches"],
            ["systemd-resolve", "--flush-caches"],
            ["nscd", "-i", "hosts"],
        ):
            if shutil.which(cmd[0]):
                run(cmd)
                return


def is_root() -> bool:
    if os.name == "nt":
        try:
            import ctypes
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except (OSError, AttributeError, ValueError):
            return False
    return hasattr(os, "geteuid") and os.geteuid() == 0


def flush_desktop_caches() -> None:
    """Drop GVFS HTTP connections that may still point at the old blocked CDN IP."""
    if os.name == "nt" or sys.platform == "darwin":
        return
    for tool in ("pkill", "killall"):
        binary = shutil.which(tool)
        if binary:
            args = [binary, "-x", "gvfsd-http"] if tool == "pkill" else [binary, "gvfsd-http"]
            try:
                subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=5, check=False)
            except (OSError, subprocess.SubprocessError):
                pass
            return


def check_privileges(path: Path, port: int | None = None) -> None:
    can_write = is_root() or os.access(path, os.W_OK)
    can_bind = is_root() or os.name == "nt" or port is None or port >= 1024
    if can_write and can_bind:
        return
    if os.name == "nt":
        print("Run this script from an Administrator terminal.", file=sys.stderr)
    elif is_root():
        print(f"Cannot write {path} even as root (is it read-only or immutable?).", file=sys.stderr)
    else:
        print(f"Root privileges required to write {path} or bind port {port}. Run with sudo.", file=sys.stderr)
    raise SystemExit(1)


# ---------------------------------------------------------------------------
# Local TLS proxy (SNI workaround)
# ---------------------------------------------------------------------------


def config_path(state_dir: Path) -> Path:
    return state_dir / CONFIG_FILE


def pid_path(state_dir: Path) -> Path:
    return state_dir / PID_FILE


def read_config(state_dir: Path) -> dict:
    path = config_path(state_dir)
    if not path.exists():
        raise RuntimeError(f"No proxy configuration in {state_dir}. Run 'apply' first.")
    return json.loads(path.read_text(encoding="utf-8"))


def write_config(state_dir: Path, config: dict) -> None:
    config_path(state_dir).write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


def run_openssl(args: list[str]) -> str:
    binary = shutil.which("openssl")
    if binary is None:
        raise RuntimeError("The 'openssl' command is required to generate the local certificate.")
    proc = subprocess.run([binary] + args, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"openssl failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout


def generate_certs(state_dir: Path) -> None:
    ca_key = state_dir / "ca.key"
    ca_crt = state_dir / "ca.crt"
    leaf_key = state_dir / "leaf.key"
    leaf_crt = state_dir / "leaf.crt"
    leaf_csr = state_dir / "leaf.csr"
    ext_file = state_dir / "leaf.ext"
    state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)

    ext_file.write_text(
        "basicConstraints=CA:FALSE\n"
        "keyUsage=digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        "subjectKeyIdentifier=hash\n"
        "authorityKeyIdentifier=keyid,issuer\n"
        f"subjectAltName=DNS:{TARGET_HOST}\n",
        encoding="utf-8",
    )
    run_openssl([
        "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
        "-nodes", "-days", "3650", "-keyout", str(ca_key), "-out", str(ca_crt),
        "-subj", f"/CN={CA_NAME}",
        "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign",
        "-addext", "subjectKeyIdentifier=hash",
    ])
    run_openssl([
        "req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
        "-nodes", "-keyout", str(leaf_key), "-out", str(leaf_csr),
        "-subj", f"/CN={TARGET_HOST}",
    ])
    run_openssl([
        "x509", "-req", "-in", str(leaf_csr), "-CA", str(ca_crt), "-CAkey", str(ca_key),
        "-CAcreateserial", "-out", str(leaf_crt), "-days", "825", "-extfile", str(ext_file),
    ])
    leaf_csr.unlink(missing_ok=True)
    os.chmod(ca_crt, 0o644)
    os.chmod(ca_key, 0o600)
    os.chmod(leaf_key, 0o600)


def ca_install_locations() -> list[Path]:
    if os.name == "nt":
        return []
    if sys.platform == "darwin":
        return []
    if Path("/etc/ca-certificates/trust-source/anchors").is_dir():
        return [Path("/etc/ca-certificates/trust-source/anchors") / f"{CA_BASENAME}.crt"]
    if Path("/etc/pki/ca-trust/source/anchors").is_dir():
        return [Path("/etc/pki/ca-trust/source/anchors") / f"{CA_BASENAME}.crt"]
    if Path("/usr/local/share/ca-certificates").is_dir():
        return [Path("/usr/local/share/ca-certificates") / f"{CA_BASENAME}.crt"]
    return []


def desktop_home() -> Path:
    """Home directory of the desktop user (not /root when invoked via sudo)."""
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user and sudo_user != "root" and os.name != "nt":
        try:
            return Path(pwd.getpwnam(sudo_user).pw_dir)
        except KeyError:
            pass
    return Path.home()


def nss_db_path() -> Path:
    return desktop_home() / ".pki" / "nssdb"


def install_ca(state_dir: Path) -> list[str]:
    """Install the local CA into the OS trust store (and NSS DB on Linux)."""
    ca_crt = state_dir / "ca.crt"
    actions: list[str] = []
    if os.name == "nt":
        run = subprocess.run(["certutil", "-addstore", "-f", "Root", str(ca_crt)],
                             capture_output=True, text=True, check=False)
        if run.returncode != 0:
            raise RuntimeError(f"Failed to add CA to Windows Root store: {run.stderr.strip()}")
        actions.append("Windows Root store")
    elif sys.platform == "darwin":
        run = subprocess.run([
            "security", "add-trusted-cert", "-d", "-r", "trustRoot",
            "-k", "/Library/Keychains/System.keychain", str(ca_crt),
        ], capture_output=True, text=True, check=False)
        if run.returncode != 0:
            raise RuntimeError(f"Failed to add CA to macOS keychain: {run.stderr.strip()}")
        actions.append("macOS System keychain")
    else:
        destinations = ca_install_locations()
        if not destinations:
            raise RuntimeError("Unsupported Linux CA trust store layout.")
        for dest in destinations:
            shutil.copy2(ca_crt, dest)
            actions.append(str(dest))
        if shutil.which("update-ca-certificates"):
            subprocess.run(["update-ca-certificates"], capture_output=True, check=False)
        elif shutil.which("trust"):
            subprocess.run(["trust", "extract-compat"], capture_output=True, check=False)
        elif shutil.which("update-ca-trust"):
            subprocess.run(["update-ca-trust", "extract"], capture_output=True, check=False)

        # Chromium/Electron (Spotify, Discord) use the NSS database on Linux.
        certutil = shutil.which("certutil")
        if certutil:
            nss_db = nss_db_path()
            nss_db.mkdir(parents=True, exist_ok=True)
            db_arg = f"sql:{nss_db}"
            if not (nss_db / "cert9.db").exists():
                subprocess.run([certutil, "-d", db_arg, "-N", "--empty-password"],
                               capture_output=True, check=False)
            run = subprocess.run(
                [certutil, "-d", db_arg, "-A", "-t", "C,,", "-n", CA_NAME, "-i", str(ca_crt)],
                capture_output=True, text=True, check=False,
            )
            # When run under sudo, restore ownership of the user's NSS DB files.
            sudo_user = os.environ.get("SUDO_USER")
            if sudo_user and hasattr(os, "geteuid") and os.geteuid() == 0:
                try:
                    pw = pwd.getpwnam(sudo_user)
                    for name in ("cert9.db", "key4.db", "pkcs11.txt"):
                        entry = nss_db / name
                        if entry.exists():
                            os.chown(entry, pw.pw_uid, pw.pw_gid)
                except KeyError:
                    pass
            if run.returncode == 0:
                actions.append(db_arg)
    return actions


def uninstall_ca(state_dir: Path) -> None:
    if os.name == "nt":
        run = subprocess.run(
            ["certutil", "-delstore", "Root", CA_NAME], capture_output=True, check=False
        )
        if run.returncode != 0:
            print("Could not remove CA from Windows Root store (remove it manually).", file=sys.stderr)
    elif sys.platform == "darwin":
        subprocess.run([
            "security", "delete-certificate", "-c", CA_NAME,
            "/Library/Keychains/System.keychain",
        ], capture_output=True, check=False)
    else:
        for dest in ca_install_locations():
            dest.unlink(missing_ok=True)
        if shutil.which("update-ca-certificates"):
            subprocess.run(["update-ca-certificates"], capture_output=True, check=False)
        elif shutil.which("trust"):
            subprocess.run(["trust", "extract-compat"], capture_output=True, check=False)
        elif shutil.which("update-ca-trust"):
            subprocess.run(["update-ca-trust", "extract"], capture_output=True, check=False)
        certutil = shutil.which("certutil")
        if certutil:
            subprocess.run(
                [certutil, "-d", f"sql:{nss_db_path()}", "-D", "-n", CA_NAME],
                capture_output=True, check=False,
            )


def read_request_head(sock: ssl.SSLSocket) -> tuple[bytes, bytes]:
    buf = b""
    while b"\r\n\r\n" not in buf:
        if len(buf) > 65536:
            raise ValueError("HTTP request headers too large")
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
    head, _, rest = buf.partition(b"\r\n\r\n")
    return head, rest


def build_upstream_request(head: bytes) -> bytes:
    """Rewrite the request to use HTTP/1.1, Host: i.scdn.co and Connection: close."""
    lines = head.decode("iso-8859-1").split("\r\n")
    if not lines:
        raise ValueError("Empty HTTP request")
    method, target, _version = (lines[0].split(" ") + ["", ""])[:3]
    if method == "PRI":
        raise ValueError("HTTP/2 is not supported by the local proxy")
    drop = {
        "host", "connection", "proxy-connection", "keep-alive",
        "upgrade", "http2-settings", "te", "trailer",
    }
    out = [f"{method} {target} HTTP/1.1", f"Host: {TARGET_HOST}", "Connection: close"]
    for line in lines[1:]:
        if not line or ":" not in line:
            continue
        name = line.split(":", 1)[0].strip().lower()
        if name not in drop:
            out.append(line)
    return ("\r\n".join(out) + "\r\n\r\n").encode("iso-8859-1")


def relay(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except (OSError, ValueError):
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def handle_connection(
    client: socket.socket,
    server_ctx: ssl.SSLContext,
    upstream_ctx: ssl.SSLContext,
    config: dict,
) -> None:
    try:
        client.settimeout(15)
        with server_ctx.wrap_socket(client, server_side=True) as tls_client:
            head, rest = read_request_head(tls_client)
            if not head:
                return
            request = build_upstream_request(head)
            with socket.create_connection((config["upstream_ip"], 443), timeout=10) as raw:
                with upstream_ctx.wrap_socket(raw, server_hostname=config["upstream_sni"]) as upstream:
                    upstream.settimeout(15)
                    upstream.sendall(request)
                    if rest:
                        upstream.sendall(rest)
                    to_client = threading.Thread(target=relay, args=(upstream, tls_client), daemon=True)
                    to_upstream = threading.Thread(target=relay, args=(tls_client, upstream), daemon=True)
                    to_client.start()
                    to_upstream.start()
                    to_client.join()
                    to_upstream.join()
    except (OSError, ssl.SSLError, ValueError) as exc:
        with _log_path.open("a", encoding="utf-8") as log:
            log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {type(exc).__name__}: {exc}\n")
    finally:
        try:
            client.close()
        except OSError:
            pass


def make_listeners(port: int) -> list[socket.socket]:
    listeners: list[socket.socket] = []
    v4 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    v4.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    v4.bind((PROXY_ADDRESS, port))
    v4.listen(64)
    listeners.append(v4)
    try:
        v6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        v6.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        v6.bind(("::1", port))
        v6.listen(64)
        listeners.append(v6)
    except OSError:
        pass
    return listeners


def cmd_daemon(state_dir: Path) -> int:
    global _log_path
    _log_path = state_dir / LOG_FILE
    config = read_config(state_dir)
    port = int(config["port"])
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(str(state_dir / "leaf.crt"), str(state_dir / "leaf.key"))
    server_ctx.set_alpn_protocols(["http/1.1"])
    upstream_ctx = ssl.create_default_context()
    upstream_ctx.set_alpn_protocols(["http/1.1"])

    listeners = make_listeners(port)
    pid_path(state_dir).write_text(str(os.getpid()), encoding="utf-8")

    def stop(_signum, _frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        while True:
            readable, _, _ = select.select(listeners, [], [], 0.5)
            for listener in readable:
                try:
                    client, _addr = listener.accept()
                except OSError:
                    continue
                threading.Thread(
                    target=handle_connection,
                    args=(client, server_ctx, upstream_ctx, config),
                    daemon=True,
                ).start()
    finally:
        for listener in listeners:
            listener.close()
        pid_path(state_dir).unlink(missing_ok=True)
    return 0


def daemon_running(state_dir: Path) -> int | None:
    path = pid_path(state_dir)
    if not path.exists():
        return None
    try:
        pid = int(path.read_text(encoding="utf-8").strip())
        if os.name == "nt":
            out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, text=True)
            return pid if str(pid) in out.stdout else None
        try:
            os.kill(pid, 0)
        except PermissionError:
            # Process exists but belongs to another user (e.g. daemon started via sudo).
            return pid
        except ProcessLookupError:
            return None
        return pid
    except (OSError, ValueError):
        return None


def stop_daemon(state_dir: Path) -> bool:
    pid = daemon_running(state_dir)
    if pid is None:
        pid_path(state_dir).unlink(missing_ok=True)
        return False
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, check=False)
        else:
            os.kill(pid, signal.SIGTERM)
            for _ in range(20):
                if daemon_running(state_dir) is None:
                    break
                time.sleep(0.1)
            else:
                os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    proc = _daemons.pop(state_dir, None)
    if proc is not None and proc.poll() is None:
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
    pid_path(state_dir).unlink(missing_ok=True)
    return True


def chown_state_dir(state_dir: Path) -> None:
    """Make state dir readable by the desktop user when setup ran under sudo."""
    sudo_user = os.environ.get("SUDO_USER")
    if not sudo_user or os.name == "nt" or not is_root():
        return
    try:
        pw = pwd.getpwnam(sudo_user)
    except KeyError:
        return
    for entry in [state_dir, *state_dir.rglob("*")]:
        try:
            os.chown(entry, pw.pw_uid, pw.pw_gid)
        except OSError:
            pass


def start_daemon(state_dir: Path) -> None:
    log = (state_dir / LOG_FILE).open("a", encoding="utf-8")
    cmd = [sys.executable, str(Path(__file__).resolve()), "--state-dir", str(state_dir), "daemon"]
    kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": log, "stderr": log}
    if os.name != "nt":
        kwargs["start_new_session"] = True
    _daemons[state_dir] = subprocess.Popen(cmd, **kwargs)
    log.close()


def check_proxy(port: int, timeout: float = 5.0) -> bool:
    """Verify the local proxy using the OS trust store and a real image request."""
    context = ssl.create_default_context()
    context.set_alpn_protocols(["http/1.1"])
    try:
        with socket.create_connection((PROXY_ADDRESS, port), timeout=timeout) as raw:
            with context.wrap_socket(raw, server_hostname=TARGET_HOST) as sock:
                sock.settimeout(timeout)
                sock.sendall(head_request())
                response = sock.recv(512)
        return " 200 " in response.split(b"\r\n", 1)[0].decode("ascii", "replace")
    except (OSError, ValueError):
        return False


def wait_for_proxy(port: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check_proxy(port, timeout=2.0):
            return True
        time.sleep(0.2)
    return False


def setup_proxy(
    hosts_path: Path,
    state_dir: Path,
    upstream_ip: str,
    bypass_sni: str,
    port: int,
) -> int:
    check_privileges(hosts_path, port)
    state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)

    generate_certs(state_dir)
    config = {
        "upstream_ip": upstream_ip,
        "upstream_sni": bypass_sni,
        "port": port,
        "address": PROXY_ADDRESS,
        "target_host": TARGET_HOST,
    }
    write_config(state_dir, config)

    stop_daemon(state_dir)
    try:
        installed = install_ca(state_dir)
        print(f"Installed local CA into: {', '.join(installed)}")
        start_daemon(state_dir)
        chown_state_dir(state_dir)
        if not wait_for_proxy(port):
            raise RuntimeError(
                "The local proxy could not be verified with the system certificate store. "
                "Check the TLS trust store and 'openssl x509' output before using it."
            )
    except (OSError, RuntimeError) as exc:
        stop_daemon(state_dir)
        uninstall_ca(state_dir)
        print(f"Proxy setup failed: {exc}", file=sys.stderr)
        return 1

    original = read_hosts(hosts_path)
    updated = strip_target_entries(original)
    updated += (
        ("\n" if updated else "")
        + f"{BLOCK_BEGIN}\n"
        + f"{PROXY_ADDRESS} {TARGET_HOST}\n"
        + f"{BLOCK_END}\n"
    )
    backup = backup_hosts(hosts_path)
    write_hosts(hosts_path, updated)
    flush_dns()
    flush_desktop_caches()

    print(f"Backup saved to {backup}")
    print(f"Routing {TARGET_HOST} through local TLS proxy on {PROXY_ADDRESS}:{port}")
    print(f"Upstream: {upstream_ip} (SNI: {bypass_sni}, Host: {TARGET_HOST})")
    print("Self-test: OK (certificate trusted, cover image fetched).")
    print("Fully quit and reopen Spotify (and Discord if you use Spotify status there).")
    return 0


def apply_hosts_mapping(hosts_path: Path, ip: str) -> int:
    check_privileges(hosts_path)
    original = read_hosts(hosts_path)
    updated = strip_target_entries(original)
    updated += (
        ("\n" if updated else "")
        + f"{BLOCK_BEGIN}\n"
        + f"{ip} {TARGET_HOST}\n"
        + f"{BLOCK_END}\n"
    )
    backup = backup_hosts(hosts_path)
    write_hosts(hosts_path, updated)
    flush_dns()
    flush_desktop_caches()
    print(f"Backup saved to {backup}")
    print(f"Added: {ip} {TARGET_HOST}")
    print("DNS cache flushed.")
    print("Fully quit and reopen Spotify (and Discord if you use Spotify status there).")
    return 0


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def print_probe_summary(label: str, results: list[ProbeResult]) -> None:
    if not results:
        print(f"{label}: no IPs to probe")
        return
    ok = [r for r in results if r.ok]
    print(f"{label}: {', '.join(r.ip for r in ok) or 'none'}")
    for r in results:
        if not r.ok:
            detail = r.error or (f"HTTP {r.status}" if r.status else "no response")
            if r.error and r.tls:
                detail += " (TLS handshake failed)"
            elif r.error and r.tcp:
                detail += " (TCP connected, TLS failed)"
            print(f"  {r.ip}: {detail}")


def cmd_status(hosts_path: Path, state_dir: Path, port: int, timeout: float) -> int:
    print(f"Hosts file: {hosts_path}")
    try:
        hosts_text = read_hosts(hosts_path)
    except OSError as exc:
        print(f"Cannot read hosts file: {exc}")
        return 1

    managed = has_managed_block(hosts_text)
    mappings = []
    for line in hosts_text.splitlines():
        code = line.split("#", 1)[0].strip()
        fields = code.split()
        if len(fields) >= 2 and TARGET_HOST in (n.lower() for n in fields[1:]):
            mappings.append(line.strip())
    print(f"Managed block present: {'yes' if managed else 'no'}")
    if mappings:
        print("Current hosts mappings for i.scdn.co:")
        for line in mappings:
            print(f"  {line}")
    else:
        print("No hosts mappings for i.scdn.co.")

    proxy_mapping = any(
        line.split("#", 1)[0].split()[:1] == [PROXY_ADDRESS] for line in mappings
    )
    if proxy_mapping:
        pid = daemon_running(state_dir)
        healthy = pid is not None and check_proxy(port)
        print(f"System resolves {TARGET_HOST} to: {', '.join(resolve_ipv4(TARGET_HOST)) or 'nothing'}")
        print(f"Local proxy: {'running (pid ' + str(pid) + ')' if pid else 'not running'}")
        print(f"Local proxy self-test: {'OK' if healthy else 'FAILED'}")
        candidates = candidate_fastly_ips()
        print_probe_summary(f"Fastly candidates (SNI={ALLOWED_SNIS[0]})",
                            probe_many(candidates, ALLOWED_SNIS[0], timeout))
        print_probe_summary(f"Fastly candidates (SNI={TARGET_HOST})",
                            probe_many(candidates, TARGET_HOST, timeout))
        if healthy:
            print("Fix is active via the local TLS proxy with SNI rewriting.")
            return 0
        print("Local proxy is broken. Run 'sudo python3 spotify_cdn_fix.py revert' and then 'apply'.")
        return 1

    diag = diagnose(timeout)
    print(f"System resolves {TARGET_HOST} to: {', '.join(diag.system_ips) or 'nothing'}")
    print_probe_summary(f"Direct HTTPS (SNI={TARGET_HOST})", diag.direct)

    if diag.mode == "ok":
        print("Spotify image CDN is reachable directly. No fix needed.")
        return 0

    if diag.bypass is not None:
        print_probe_summary(f"Fastly candidates (SNI={diag.bypass_sni})", diag.bypass)

    if diag.mode == "sni_blocked":
        pid = daemon_running(state_dir)
        healthy = pid is not None and check_proxy(port)
        print(f"Diagnosis: TLS SNI blocking — DPI drops SNI={TARGET_HOST} on all IPs.")
        print("Editing /etc/hosts alone cannot help: Spotify still sends the blocked SNI.")
        print(f"Local proxy: {'running (pid ' + str(pid) + ')' if pid else 'not running'}")
        if pid:
            print(f"Local proxy self-test: {'OK' if healthy else 'FAILED'}")
        if healthy and mappings and any(PROXY_ADDRESS in m for m in mappings):
            print("Fix is active. Fully quit and reopen Spotify (and Discord if needed).")
            return 0
        print("Run 'apply' to set up the local TLS proxy with SNI rewriting.")
        return 1

    if diag.mode == "ip_blocked":
        print("Diagnosis: IP-level blocking — Fastly works with the normal SNI.")
        print(f"Run 'apply' to point {TARGET_HOST} at {diag.working_ip} in the hosts file.")
        return 1

    print("Diagnosis: no working Spotify CDN IP found from this network.")
    print("Check your network connection or use a VPN.")
    return 2


def cmd_apply(
    hosts_path: Path,
    state_dir: Path,
    force: bool,
    port: int,
    upstream_ip: str | None,
    bypass_sni: str | None,
    timeout: float,
) -> int:
    hosts_text = read_hosts(hosts_path)
    proxy_mapping = any(
        line.split("#", 1)[0].split()[:1] == [PROXY_ADDRESS]
        for line in hosts_text.splitlines()
    )
    if proxy_mapping and (state_dir / CONFIG_FILE).exists():
        config = read_config(state_dir)
        healthy = daemon_running(state_dir) is not None and check_proxy(int(config["port"]))
        if healthy and not force and int(config["port"]) == port:
            print(f"Fix is already active via the local TLS proxy on {PROXY_ADDRESS}:{config['port']}.")
            return 0
        if not healthy and not force:
            print("Local proxy is not healthy; re-setting it up.")
            return setup_proxy(
                hosts_path, state_dir, config["upstream_ip"], config["upstream_sni"],
                int(config["port"]),
            )

    diag = diagnose(timeout)
    if diag.mode == "ok" and not force:
        print(f"Spotify image CDN already works via {', '.join(r.ip for r in diag.direct if r.ok)}.")
        print("No changes needed. Use --force to rewrite the mapping anyway.")
        return 0

    if diag.mode == "unreachable" and not (upstream_ip and bypass_sni):
        print("Could not find a working Spotify CDN IP from this network.", file=sys.stderr)
        print("No changes were made.", file=sys.stderr)
        return 1

    if diag.mode == "sni_blocked" or upstream_ip or bypass_sni:
        ip = upstream_ip or diag.working_ip
        sni = bypass_sni or diag.bypass_sni
        if not ip or not sni:
            print("Could not determine a working upstream IP and SNI.", file=sys.stderr)
            return 1
        if (upstream_ip or bypass_sni) and not verify_upstream(ip, sni, timeout).ok:
            print(f"Upstream {ip} with SNI {sni} did not serve a valid cover image.", file=sys.stderr)
            return 1
        return setup_proxy(hosts_path, state_dir, ip, sni, port)

    # Classic IP-level blocking (or --force while direct access works): hosts entry is sufficient.
    stop_daemon(state_dir)
    if (state_dir / "ca.crt").exists():
        uninstall_ca(state_dir)
    ip = next((r.ip for r in diag.direct if r.ok), None) or diag.working_ip
    return apply_hosts_mapping(hosts_path, ip or "")


def cmd_revert(hosts_path: Path, state_dir: Path) -> int:
    stopped = stop_daemon(state_dir)
    if (state_dir / "ca.crt").exists():
        try:
            uninstall_ca(state_dir)
        except (OSError, RuntimeError) as exc:
            print(f"Warning: could not remove local CA: {exc}", file=sys.stderr)
    check_privileges(hosts_path)
    original = read_hosts(hosts_path)
    if not has_target_entry(original):
        print(f"No {TARGET_HOST} entries found in {hosts_path}.")
        if stopped:
            print("Stopped local proxy.")
        shutil.rmtree(state_dir, ignore_errors=True)
        return 0
    updated = strip_target_entries(original)
    backup = backup_hosts(hosts_path)
    write_hosts(hosts_path, updated)
    flush_dns()
    flush_desktop_caches()
    print(f"Backup saved to {backup}")
    print(f"Removed {TARGET_HOST} hosts entries and flushed DNS.")
    if stopped:
        print("Stopped local proxy.")
    shutil.rmtree(state_dir, ignore_errors=True)
    print("Fully quit and reopen Spotify.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fix missing Spotify album art (handles both IP and TLS SNI blocking)."
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="apply",
        choices=("apply", "status", "revert", "daemon"),
        help="action to perform (default: apply)",
    )
    parser.add_argument("--hosts-file", type=Path, default=None, help="use an alternate hosts file")
    parser.add_argument("--state-dir", type=Path, default=None, help="directory for proxy certs and config")
    parser.add_argument("--port", type=int, default=DEFAULT_PROXY_PORT, help="local proxy port (default: 443)")
    parser.add_argument("--upstream-ip", default=None, help="override the Fastly upstream IP")
    parser.add_argument("--sni", default=None, help="override the upstream TLS SNI")
    parser.add_argument("--timeout", type=float, default=4.0, help="probe timeout in seconds")
    parser.add_argument("--force", action="store_true", help="rewrite the mapping even if i.scdn.co works")
    args = parser.parse_args()

    hosts_path = args.hosts_file or default_hosts_path()
    state_dir = args.state_dir or default_state_dir()

    if args.command == "daemon":
        return cmd_daemon(state_dir)
    if args.command == "status":
        return cmd_status(hosts_path, state_dir, args.port, args.timeout)
    if args.command == "revert":
        return cmd_revert(hosts_path, state_dir)
    return cmd_apply(
        hosts_path, state_dir, args.force, args.port,
        args.upstream_ip, args.sni, args.timeout,
    )


if __name__ == "__main__":
    raise SystemExit(main())
