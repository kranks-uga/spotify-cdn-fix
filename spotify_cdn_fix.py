#!/usr/bin/env python3
"""Fix missing Spotify cover art by routing i.scdn.co to Spotify's Fastly CDN.

No third-party dependencies. Works on Linux, macOS and Windows.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import os
import shutil
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path

BLOCK_BEGIN = "# >>> spotify-cdn-fix >>>"
BLOCK_END = "# <<< spotify-cdn-fix <<<"
TARGET_HOST = "i.scdn.co"
FASTLY_DNS_HOSTS = ("mosaic.scdn.co", "image-cdn-fa.spotifycdn.com")
FALLBACK_FASTLY_IPS = ("199.232.174.248", "199.232.174.250")
TEST_IMAGE = "ab67616d0000b273c9a81fd67e569655c7193a38"


def default_hosts_path() -> Path:
    if os.name == "nt":
        root = os.environ.get("SystemRoot", r"C:\Windows")
        return Path(root) / "System32" / "drivers" / "etc" / "hosts"
    return Path("/etc/hosts")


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


def probe_ip(ip: str, timeout: float = 4.0) -> bool:
    """Return True if ip serves i.scdn.co album art with a valid certificate."""
    request = (
        f"HEAD /image/{TEST_IMAGE} HTTP/1.1\r\n"
        f"Host: {TARGET_HOST}\r\n"
        "User-Agent: spotify-cdn-fix\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")
    try:
        with socket.create_connection((ip, 443), timeout=timeout) as raw:
            with ssl.create_default_context().wrap_socket(
                raw, server_hostname=TARGET_HOST
            ) as sock:
                sock.settimeout(timeout)
                sock.sendall(request)
                response = sock.recv(512)
        first_line = response.split(b"\r\n", 1)[0].decode("ascii", "replace")
        return " 200 " in first_line
    except (OSError, ValueError):
        return False


def probe_many(ips: list[str]) -> list[str]:
    if not ips:
        return []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(ips))) as pool:
        results = list(pool.map(probe_ip, ips))
    return [ip for ip, ok in zip(ips, results) if ok]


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


def check_privileges(path: Path) -> None:
    if os.access(path, os.W_OK):
        return
    if os.name == "nt":
        print("Run this script from an Administrator terminal.", file=sys.stderr)
    else:
        print(f"Permission denied for {path}. Run with sudo.", file=sys.stderr)
    raise SystemExit(1)


def cmd_status(hosts_path: Path) -> int:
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

    system_ips = resolve_ipv4(TARGET_HOST)
    print(f"System resolves i.scdn.co to: {', '.join(system_ips) or 'nothing'}")
    working = probe_many(system_ips)
    if working:
        print(f"Spotify image CDN reachable via: {', '.join(working)}")
        return 0

    candidates = candidate_fastly_ips()
    working_fastly = probe_many(candidates)
    print("Spotify image CDN is NOT reachable through current resolution.")
    if working_fastly:
        print(f"Working Fastly IP(s): {', '.join(working_fastly)}")
        print("Run 'apply' to fix it.")
        return 1
    print("No working Fastly IP found from this network.")
    return 2


def cmd_apply(hosts_path: Path, force: bool) -> int:
    system_ips = resolve_ipv4(TARGET_HOST)
    working = probe_many(system_ips)
    if working and not force:
        print(f"Spotify image CDN already works via {', '.join(working)}.")
        print("No changes needed. Use --force to rewrite the hosts mapping anyway.")
        return 0

    candidates = candidate_fastly_ips()
    print(f"Probing Fastly candidates for {TARGET_HOST}...")
    working_candidates = probe_many(candidates)
    if not working_candidates:
        print(
            "Could not find a Fastly IP that serves i.scdn.co from this network.",
            file=sys.stderr,
        )
        print("No changes were made.", file=sys.stderr)
        return 1

    chosen_ip = working_candidates[0]
    check_privileges(hosts_path)
    original = read_hosts(hosts_path)
    updated = strip_target_entries(original)
    updated += (
        ("\n" if updated else "")
        + f"{BLOCK_BEGIN}\n"
        + f"{chosen_ip} {TARGET_HOST}\n"
        + f"{BLOCK_END}\n"
    )

    backup = backup_hosts(hosts_path)
    write_hosts(hosts_path, updated)
    flush_dns()

    print(f"Backup saved to {backup}")
    print(f"Added: {chosen_ip} {TARGET_HOST}")
    print("DNS cache flushed.")
    print("Fully quit and reopen Spotify (and Discord if you use Spotify status there).")
    return 0


def cmd_revert(hosts_path: Path) -> int:
    check_privileges(hosts_path)
    original = read_hosts(hosts_path)
    if not has_target_entry(original):
        print(f"No {TARGET_HOST} entries found in {hosts_path}.")
        return 0
    updated = strip_target_entries(original)

    backup = backup_hosts(hosts_path)
    write_hosts(hosts_path, updated)
    flush_dns()
    print(f"Backup saved to {backup}")
    print(f"Removed {TARGET_HOST} hosts entries and flushed DNS.")
    print("Fully quit and reopen Spotify.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fix missing Spotify album art by routing i.scdn.co through Spotify's Fastly CDN."
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="apply",
        choices=("apply", "status", "revert"),
        help="action to perform (default: apply)",
    )
    parser.add_argument(
        "--hosts-file",
        type=Path,
        default=None,
        help="use an alternate hosts file (for testing)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="rewrite the mapping even if i.scdn.co currently works",
    )
    args = parser.parse_args()
    hosts_path = args.hosts_file or default_hosts_path()

    if args.command == "status":
        return cmd_status(hosts_path)
    if args.command == "revert":
        return cmd_revert(hosts_path)
    return cmd_apply(hosts_path, args.force)


if __name__ == "__main__":
    raise SystemExit(main())
