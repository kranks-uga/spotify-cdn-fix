# spotify-cdn-fix

Fixes missing **Spotify cover art / album images** (and missing cover images in Discord's Spotify status) when Spotify's image CDN is blocked by your ISP or DPI.

## The problem

Spotify serves cover images from `i.scdn.co`, which often resolves to Akamai (`2.16.56.x`). On some networks (notably in Russia) TCP connects, but the TLS/HTTP exchange hangs, so the client gets no images while music still plays normally through other Spotify endpoints.

The same images are also available from Spotify's Fastly CDN (`199.232.174.248` / `199.232.174.250`). If `i.scdn.co` is pointed at a Fastly IP, image loading works again.

## What the script does

1. Checks whether `i.scdn.co` is already reachable.
2. Finds a Fastly IP that serves `https://i.scdn.co/image/...` with a valid certificate by probing candidates from `mosaic.scdn.co` and `image-cdn-fa.spotifycdn.com` (plus fallback IPs).
3. Backs up your hosts file and adds a small managed block:
   ```
   # >>> spotify-cdn-fix >>>
   199.232.174.248 i.scdn.co
   # <<< spotify-cdn-fix <<<
   ```
4. Flushes the DNS cache.
5. Tells you to restart Spotify (and Discord).

No dependencies beyond Python 3. Linux, macOS and Windows are supported.

## Usage

### Linux / macOS

```bash
# Check current state (no root required)
python3 spotify_cdn_fix.py status

# Fix it
sudo python3 spotify_cdn_fix.py

# Remove the mapping
sudo python3 spotify_cdn_fix.py revert
```

### Windows

Run from an **Administrator** terminal:

```powershell
py spotify_cdn_fix.py status
py spotify_cdn_fix.py
py spotify_cdn_fix.py revert
```

If the script reports that `i.scdn.co` is already reachable, it makes no changes. Use `--force` to rewrite the mapping anyway (for example, to migrate manual hosts entries into the managed block):

```bash
sudo python3 spotify_cdn_fix.py --force
```

Then **fully quit and reopen Spotify** (and Discord if you use the Spotify status there).

### Testing with a custom hosts file

```bash
python3 spotify_cdn_fix.py --hosts-file /tmp/hosts.test --force apply
python3 spotify_cdn_fix.py --hosts-file /tmp/hosts.test revert
```

## Phones and routers

You cannot edit `/etc/hosts` on Android or iOS without root, but you can apply the same DNS rewrite on your network:

- **Home router / AdGuard Home / Pi-hole / dnsmasq:**
  - Add DNS rewrite / local A record: `i.scdn.co` → `199.232.174.248`
  - dnsmasq example:
    ```
    address=/i.scdn.co/199.232.174.248
    ```
- **Android:** set **Private DNS** to your AdGuard Home / NextDNS DoT endpoint and add the same rewrite in that service's dashboard (NextDNS has *Rewrites*, AdGuard Home has *DNS rewrites*).
- **iPhone:** install a DoT/DoH configuration profile pointing to the same DNS service.

If the Fastly IP stops working later, rerun the script on a computer to see which IP is currently validated and update your DNS rewrite.

## Revert

```bash
sudo python3 spotify_cdn_fix.py revert
```

This removes the managed block and any `i.scdn.co` entries from the hosts file. A timestamped backup of the previous hosts file is saved next to it (`hosts.bak-...`).

## License

MIT
