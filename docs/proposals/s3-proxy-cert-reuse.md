# S3 proxy: survive rerolls without exhausting the TLS cert limit

Status: proposal / not implemented. Captures the plan after an incident.

## Problem

The `S3Proxy` is a single-instance ASG. Each reroll (`--restart-instances
--only S3Proxy`) launches a **new node** that runs `tailscale serve`, which
provisions a fresh TLS cert for `<hostname>.<tailnet>.ts.net` via Let's Encrypt
(DNS-01). Let's Encrypt caps **5 certs per exact name per 168h**. A handful of
rerolls in a week exhausts it; after that `tailscaled` can't get a cert:

```
getCertPEM: 429 rateLimited: too many certificates (5) already issued for this
exact set of identifiers in the last 168h0m0s, retry after <ts> UTC
```

With no cert, `tailscale serve :443` fails the TLS handshake → the **tailnet
proxy is dark**: private report access + all `/cidb*` ClickHouse routes stop
responding. Caddy and the tailnet device stay healthy (so VPC-internal listeners
like the CIDB write port keep working), which makes it look confusing. It
self-heals only when the oldest of the 5 certs ages out of the 168h window.

Incident: ~6 proxy rerolls over two days (iterating on the `/cidb` read/write
routes) tripped the limit; tailnet reports + `/cidb` were down ~a day until the
window freed a slot.

## Fixes (do #1; #2 and #3 are strong complements)

### 1. Cache the `tailscale serve` cert across rerolls (direct fix)

Persist `/var/lib/tailscale/certs/` so a replacement node **reuses** the existing
cert instead of asking LE. The cert is for the DNS name (not the node's machine
key), so any node answering as `praktika-ci` can serve it.

- **Store:** an SSM **SecureString** param (e.g. `praktika-s3-proxy-ts-certs`),
  value = `base64(tar -cz -C /var/lib/tailscale certs)`. SecureString because it
  holds the private key; the artifact bucket is public, so S3 is not an option.
  Advanced tier (8 KB) to fit cert chain + key.
- **Restore (boot, before `tailscale serve`):** `aws ssm get-parameter
  --with-decryption … | base64 -d | tar -xz -C /var/lib/tailscale`. Suppress
  `set -x` around it (private key). tailscaled finds a valid cert in its cache
  and serves it with **no LE request** (only renews near expiry).
- **Back up (timer):** a `ts-cert-backup` systemd timer (OnBootSec≈3m,
  OnUnitActiveSec≈1h) tars `certs/` and `ssm put-parameter --overwrite`, so the
  first provision and later renewals are captured. Optionally self-warm after
  serve (`curl -s https://$TS_FQDN/ >/dev/null || true`) to trigger the initial
  provision so the first backup has something to store.
- **IAM:** `ssm:GetParameter` + `ssm:PutParameter` on that one param ARN.
- **Wiring:** `S3Proxy.ts_cert_cache_ssm: str = ""` (empty = disabled);
  `projects.py` sets `praktika-s3-proxy-ts-certs`. Rendered into `user_data` via
  a new `__TS_CERT_SSM__` placeholder (restore block + backup unit).
- **Seeding:** only the first provision after this lands uses an LE slot; it must
  happen when a slot is free (after the current rate-limit window). One reroll
  then seeds the cache; every reroll after that is LE-free.

Net: ~1 cert per ~60–90 days (renewal), never per-reroll → the limit is never a
factor again.

### 2. Make the proxy SSM-managed → apply changes live, without rerolling

Most changes here were to Caddy config / `user_data` and only needed a config
reload, not a new node. The box runs the SSM agent but the role lacks
permissions (`AmazonSSMManagedInstanceCore`), so it can't be managed (console
shows "instance management role is not configured"). Add that managed policy to
the proxy role, then push Caddyfile edits via `ssm send-command` +
`systemctl reload caddy` — **no reroll, no cert churn, faster iteration**. This
removes the main *reason* rerolls happened.

### 3. Operational: batch proxy changes into one roll

Validate rendered `user_data` locally (`s3_proxy_user_data(...)`) and fold all
pending `user_data`/IAM changes into a single deploy + one roll. Avoid
iterative reroll-debug loops. (Captured in memory: "Batch S3 proxy rerolls".)

### Fallback: rename for immediate recovery

If the limit is already hit and the outage can't wait for the window, change the
proxy `hostname` (new exact-identifier set → fresh LE quota → immediate cert).
Cost: the tailnet URL changes (bookmarks / `/cidb` links move). Avoid as routine.

## Recommendation

Implement **#1** (cert cache) as the durable fix and **#2** (SSM-managed) so
routine changes don't reroll at all; keep **#3** as the working habit. Deploy #1
with a single reroll once the LE window has a free slot, which seeds the cache;
thereafter rerolls are cert-free.
