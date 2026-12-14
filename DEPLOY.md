# Deploying the web service

This guide runs the web UI and API at `gap.aospstack.com` and `compare.aospstack.com` on
the internal server `192.168.3.67`. The service is a single Docker container, with no
database and no external dependencies.

## 1. Run it

On `192.168.3.67`:

```bash
git clone https://github.com/hemangpandhi/manifest_gap_comparison.git
cd manifest_gap_comparison
cp hosts.example.json hosts.json      # edit it, or use: echo '{"hosts": []}' > hosts.json
docker compose up -d --build
curl -s localhost/healthz             # -> ok
```

The container listens on host port 80 by default. Port 80 was free on this server when we
checked; OpenGrok uses 8080. To pick another port, run
`GAP_HTTP_PORT=8090 docker compose up -d`.

To update: `git pull && docker compose up -d --build`. Jobs and the commit cache live in
the `gap-data` volume and survive restarts and upgrades. A job that was running during a
restart is re-queued automatically.

## 2. DNS

Point both names at the server with one of these:

* **Internal DNS** (recommended): add A records `gap.aospstack.com` and
  `compare.aospstack.com` → `192.168.3.67`.
* **Public DNS for aospstack.com**: you can add the same A records pointing at the private
  IP. They resolve everywhere but only work on your LAN. Some routers block public names
  that resolve to private IPs (DNS-rebinding protection); whitelist the domain if so.
* **Quick test** on one machine: add `192.168.3.67 gap.aospstack.com compare.aospstack.com`
  to `/etc/hosts`.

## 3. HTTPS (optional)

Plain HTTP is fine on a trusted LAN. For HTTPS, put Caddy in front, using
`deploy/Caddyfile`, and stop publishing port 80 from the `gap` service. A LAN-only host
can't pass Let's Encrypt's HTTP challenge, so use one of these:

* the DNS challenge, using a Caddy build with your DNS provider's plugin and an API token, or
* `tls internal` (a self-signed CA; install Caddy's root certificate on clients).

## 4. Private Gerrit / Gitiles

Add each private server to `hosts.json`:

```json
{
  "allow_unknown_hosts": true,
  "hosts": [{
    "name": "corp",
    "gitiles": "https://gerrit.example.corp/plugins/gitiles",
    "match": ["https://gerrit.example.corp", "ssh://gerrit.example.corp:29418"],
    "user": "gap-bot",
    "password_env": "CORP_GERRIT_PASSWORD",
    "rate": 20
  }]
}
```

| Field | Meaning |
|---|---|
| `gitiles` | Gitiles base URL. For Gerrit with the gitiles plugin, this is usually `https://<gerrit>/plugins/gitiles`. |
| `match` | URL prefixes, as they appear in manifest `<remote fetch>` values, that this host serves. A `ssh://` fetch URL is mapped to the HTTPS Gitiles host. |
| `user`, `password_env` | A Gerrit **HTTP password** for a read-only bot account (Gerrit → Settings → HTTP Credentials). Set the variable in `docker-compose.yml`, or in an `.env` file next to it. Requests go to the authenticated `/a/` endpoints. |
| `rate` | Maximum requests per second to this host. |

The host then appears in the UI's **Manifest repository → Host** list, so manifests stored
on it can be selected by tag or branch. Projects in any manifest are matched to hosts by
their fetch URL.

**Security:** the service has no login. Anyone who can reach it can compare the private
repositories configured here and read their commit subjects and authors. That's acceptable
on a trusted LAN. Do **not** expose the service to the internet (port-forwarding, Cloudflare
Tunnel and so on) while private hosts are configured, unless you add authentication in
front, such as Cloudflare Access or a reverse proxy with basic auth.

Set `GAP_ALLOW_URLS=0` to stop the server fetching manifests from arbitrary URLs; only
configured Gitiles hosts will be used. Set `"allow_unknown_hosts": false` to stop it
contacting unlisted Gitiles hosts. Use both if you don't want the server making requests
on users' behalf.

## 5. Public access through a Cloudflare tunnel

`compare.aospstack.com` is published through the `minipc` tunnel on `192.168.3.67`:

```yaml
# ~/.cloudflared/minipc.yml, before the final http_status:404 rule
  - hostname: compare.aospstack.com
    service: http://192.168.3.67:8090
```

with the container bound to the LAN address only (`.env`: `GAP_BIND=192.168.3.67`,
`GAP_HTTP_PORT=8090`) and a DNS route created once with
`cloudflared tunnel route dns minipc compare.aospstack.com`.

The defaults are safe for public use:

* `GAP_BLOCK_PRIVATE=1`: manifest URLs, and any Gitiles host not listed in `hosts.json`, must
  resolve to public addresses, and redirects are checked too. Nobody can use the service to
  reach LAN services.
* `GAP_RATE_PER_HOUR=10` new comparisons per client IP (from `CF-Connecting-IP`), and at most
  `GAP_MAX_QUEUED=20` queued. Cached results and existing reports are never limited.
* Keep `hosts.json` free of private Gerrit hosts while the service is public, or put
  Cloudflare Access in front of it.

## 6. Sizing and limits

* A full cross-branch comparison, such as LTS 7 → 17 r1, makes several thousand Gitiles
  requests. It takes about 30–40 minutes on the first run against googlesource, mostly
  because of googlesource's rate limits. Results are cached per project for immutable
  revisions (tags and SHAs), so later comparisons that share releases are much faster.
* `GAP_WORKERS` (default 2) sets how many comparisons run at once. Raising it mostly
  increases how often googlesource answers HTTP 429.
* Disk: each job stores a few MB. The cache grows by roughly 1–5 MB per compared project
  pair. To prune old jobs, delete directories under `/data/jobs/` in the volume.
