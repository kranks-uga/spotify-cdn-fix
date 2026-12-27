# spotify-cdn-fix

Fixes missing **Spotify cover art / album images** (and missing cover images in Discord's Spotify status) when Spotify's image CDN is blocked by your ISP or DPI.

## The problem

Spotify serves cover images from `i.scdn.co`. On many networks the DPI blocks this host by **TLS SNI**: TCP connects, but the TLS handshake hangs, so images never load while music plays normally through other Spotify endpoints.

There are two failure modes:

- **IP-level blocking** — `i.scdn.co` resolves to an unreachable CDN IP, but works on Spotify's Fastly CDN (`146.75.118.248` / `146.75.118.250` / `199.232.174.248` / `199.232.174.250`). A `/etc/hosts` entry is enough.
- **TLS SNI-level blocking** (currently widespread) — the handshake to `i.scdn.co` hangs **on every IP**, because the DPI inspects the SNI. The same Fastly IPs serve the exact same images with a different SNI, e.g. `mosaic.scdn.co` (their certificate is `*.scdn.co`, so it also covers `i.scdn.co`). Since `/etc/hosts` cannot change the SNI, the script sets up a local TLS proxy instead:
  - generates a local CA and a certificate for `i.scdn.co`, installs the CA into the OS trust store,
  - adds `127.0.0.1 i.scdn.co` to hosts,
  - runs a background proxy on `127.0.0.1:443` that forwards requests to Fastly with `SNI=mosaic.scdn.co` and `Host: i.scdn.co`,
  - self-tests the whole chain before touching hosts.

No third-party Python dependencies (only the `openssl` CLI for certificate generation). Linux, macOS and Windows are supported.

## Usage

### Linux / macOS

```bash
# Diagnose (no root required): tells IP-level vs SNI-level blocking
python3 spotify_cdn_fix.py status

# Fix it (sets up the proxy when SNI is blocked, or a hosts entry when only the IP is blocked)
sudo python3 spotify_cdn_fix.py

# Remove the mapping, stop the proxy and remove the local CA
sudo python3 spotify_cdn_fix.py revert
```

### Windows

Run from an **Administrator** terminal:

```powershell
py spotify_cdn_fix.py status
py spotify_cdn_fix.py
py spotify_cdn_fix.py revert
```

If `i.scdn.co` is already reachable, the script makes no changes. Use `--force` to rewrite the mapping anyway (for example, to migrate manual hosts entries into the managed block).

Then **fully quit and reopen Spotify** (and Discord if you use the Spotify status there).

### Options

| Option | Default | Description |
| --- | --- | --- |
| `--hosts-file PATH` | `/etc/hosts` (Windows: `%SystemRoot%\System32\drivers\etc\hosts`) | use an alternate hosts file |
| `--state-dir PATH` | OS data dir (`~/.local/share/spotify-cdn-fix` on Linux) | certs, config, PID and log of the local proxy |
| `--port PORT` | `443` | local proxy port (ports < 1024 require root on Linux/macOS) |
| `--upstream-ip IP` | auto-detected | override the Fastly upstream IP |
| `--sni HOST` | `mosaic.scdn.co` | override the upstream TLS SNI |
| `--timeout SEC` | `4.0` | probe timeout |
| `--force` | off | rewrite the mapping even if `i.scdn.co` works |

The `daemon` command runs the proxy in the foreground; `apply` starts it in the background. Logs go to `<state-dir>/proxy.log`.

### Testing with a custom hosts file

```bash
python3 spotify_cdn_fix.py --hosts-file /tmp/hosts.test --state-dir /tmp/state.test --port 18443 --force apply
python3 spotify_cdn_fix.py --hosts-file /tmp/hosts.test --state-dir /tmp/state.test --port 18443 status
python3 spotify_cdn_fix.py --hosts-file /tmp/hosts.test --state-dir /tmp/state.test revert
```

Unit tests (stdlib only):

```bash
python3 -m unittest -v test_spotify_cdn_fix.py
# include a live end-to-end proxy check:
SPOTIFY_CDN_FIX_LIVE=1 python3 -m unittest -v test_spotify_cdn_fix.py
```

### Troubleshooting the proxy

- `status` shows whether the local proxy is running and whether its self-test (system CA trust + real image fetch) passes.
- On Linux, Spotify/Discord are Chromium/Electron apps: if `certutil` is available, the CA is also added to `~/.pki/nssdb`. If you use a **Flatpak/Snap** build of Spotify, it has an isolated trust store — copy `<state-dir>/ca.crt` into the sandbox's trust store or use the non-sandboxed build.
- If the proxy cannot start, check `<state-dir>/proxy.log` (e.g. port 443 already in use by another service → run with `--port`).
- GNOME Shell's media menu loads cover art through GIO/GVFS (`gvfsd-http`). `apply`/`revert` restart `gvfsd-http` automatically; if the art was cached before the fix, switch tracks or log out/in.
- `revert` stops the proxy, removes the local CA and cleans up the hosts file; a timestamped backup (`hosts.bak-...`) is saved next to it.

## Phones and routers

You cannot edit `/etc/hosts` or run a local TLS proxy on Android or iOS without root, but you can apply the DNS rewrite on your network **if the blocking is IP-level only**:

- **Home router / AdGuard Home / Pi-hole / dnsmasq:**
  - Add DNS rewrite / local A record: `i.scdn.co` → `146.75.118.248`
  - dnsmasq example:
    ```
    address=/i.scdn.co/146.75.118.248
    ```
- **Android:** set **Private DNS** to your AdGuard Home / NextDNS DoT endpoint and add the same rewrite in that service's dashboard.
- **iPhone:** install a DoT/DoH configuration profile pointing to the same DNS service.

If the DPI blocks by SNI, a DNS rewrite will **not** help — use a VPN or an ECH-capable client/proxy on the phone/router.

## Revert

```bash
sudo python3 spotify_cdn_fix.py revert
```

This stops the proxy, removes the local CA, removes the managed block and any `i.scdn.co` entries from the hosts file, and flushes the DNS cache.

## License

MIT
