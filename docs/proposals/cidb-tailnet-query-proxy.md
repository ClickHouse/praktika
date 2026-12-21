# CIDB tailnet query proxy — read-only SQL over the S3 proxy, no credentials

**Goal.** Let a human on the tailnet run **read-only SQL against CIDB** (the CI
ClickHouse: `checks`, `component_logs`, …) with **no AWS and no ClickHouse
credentials**, by extending the existing S3 report proxy's Caddy with a
`/cidb` route. This closes the loop opened by the component-logs datalake and
`Result.ext["host"]`: today you can glob the raw parquet logs login-free
(ClickHouse/praktika#190), but the richer, indexed CI history in CIDB still
needs the `admin` password out of SSM. This makes the common case — *read* CI
history — as frictionless as reading a report.

Related: ClickHouse/praktika#189 (`Result.ext["host"] = {instance_id, pool}`),
ClickHouse/praktika#190 (prefix-scoped `ListObjectsV2` through the proxy).

## Why this is simpler than the S3 case

The S3 proxy needs a Python signer because S3 auth is **credential-based**
(SigV4). CIDB auth is **network-based**: runners write to CIDB *without a
password* — access is gated by the ClickHouse `<networks>` CIDR ACL plus the
EC2 security group (`cidb_cluster.py:26-31`). The S3 proxy box already sits
inside that VPC CIDR. So reaching CIDB from the proxy is a **plain HTTP
`reverse_proxy`** to `http://<cidb>:8123` — no signing, no sidecar. The
ClickHouse HTTP interface (`?query=…` or POST body) proxies through Caddy
unchanged.

The whole feature is: one Caddy route + one read-only ClickHouse user + one
security-group rule.

## The one hazard, and the control

The password-less user runners use has **INSERT** (that is how they write check
rows). Forwarding *that* user to the tailnet would let anyone forge CI records
or run arbitrary SQL. So the proxy must pin a **dedicated read-only user**, and
never let the client choose the user.

1. **A read-only ClickHouse user on CIDB** (added in `cidb_user_data`, alongside
   the existing runner + `admin` users):

   ```xml
   <!-- profile: SELECT only, no writes, no dangerous settings -->
   <profiles>
     <tailnet_ro>
       <readonly>1</readonly>
       <allow_ddl>0</allow_ddl>
       <max_execution_time>30</max_execution_time>
       <max_result_rows>1000000</max_result_rows>
       <max_memory_usage>5000000000</max_memory_usage>
     </tailnet_ro>
   </profiles>
   <users>
     <tailnet_ro>
       <no_password/>                 <!-- gated by the same <networks> VPC ACL -->
       <networks><ip>__VPC_CIDR__</ip></networks>
       <profile>tailnet_ro</profile>
       <quota>tailnet_ro</quota>
       <!-- optional: restrict to the two DBs humans actually read -->
       <databases><database>default</database></databases>
     </tailnet_ro>
   </users>
   <quotas>
     <tailnet_ro><interval><duration>60</duration><queries>120</queries></interval></tailnet_ro>
   </quotas>
   ```

   `readonly=1` blocks every INSERT/ALTER/DROP and any `SET` of a non-readonly
   setting; `allow_ddl=0`, `max_execution_time`, `max_result_rows`,
   `max_memory_usage` and the quota cap a runaway or abusive query. Privilege
   enforcement is ClickHouse's job, not Caddy's.

2. **Caddy pins the user and strips client auth**, so a tailnet caller cannot
   escalate to the runner or `admin` user:

   ```caddy
   # New handler in the existing :8080 Caddy block (s3_proxy_user_data.sh),
   # BEFORE the @get_head S3 handler so /cidb never hits the signer.
   handle /cidb* {
       uri strip_prefix /cidb
       reverse_proxy __CIDB_HTTP_ENDPOINT__ {       # e.g. http://10.0.x.y:8123
           header_up X-ClickHouse-User tailnet_ro   # force the RO user
           header_up -X-ClickHouse-Key              # drop any client-supplied key
           header_up -Authorization                 # drop basic-auth too
       }
   }
   ```

   `tailscale serve` already terminates TLS and injects `Tailscale-User-Login`,
   which the existing JSON access log records — so every CIDB query is attributed
   to a tailnet identity for audit, same as S3/`/term` today.

3. **Security-group ingress.** CIDB authorizes `8123`/`9000` only from its own
   SG (`cidb_cluster.py:199-216`, `{vpc}-sg`), and the proxy runs in a separate
   SG (`praktika-s3-proxy`). The CH `<networks>` ACL already covers the proxy's
   VPC IP, but the SG layer does not — so deployment must add an ingress rule on
   the CIDB SG allowing the S3-proxy SG on `8123` (HTTP only; native `9000` is
   out of scope — see below).

## Wiring

- `S3Proxy` gains an opt-in `cidb_query: bool = False` (or a `cidb_endpoint:
  str`). When set, `s3_proxy.py` resolves the CIDB HTTP endpoint from the SSM
  connection blob it can already read (`CIDB.from_connection_secret` →
  `{"url"}`), threads it into the Caddyfile via a `__CIDB_HTTP_ENDPOINT__`
  placeholder (like `__PROXIED_BUCKETS__`), and adds the CIDB-SG ingress rule
  at deploy.
- The read-only user block is rendered into `user_data_cidb.sh` from the same
  `vpc_cidr` the runner/admin users already use.
- Default **off**: no behavior change until a project opts in, mirroring the
  object-only → list posture of #190.

## Client usage

```bash
# curl — one GET, no creds, over the tailnet
curl -s 'https://praktika-ci.tail983ac.ts.net/cidb/?query=' --data-binary \
  "SELECT check_name, count() FROM default.checks WHERE check_start_time > now() - INTERVAL 1 DAY GROUP BY check_name ORDER BY 2 DESC LIMIT 20 FORMAT PrettyCompact"

# clickhouse-local against the proxied HTTP endpoint
clickhouse local -q "SELECT * FROM url('https://praktika-ci.tail983ac.ts.net/cidb/?query=SELECT%20...','TSV')"
```

The existing `ci/scripts/query_component_logs.py` reader could grow a
`--cidb` mode that targets this endpoint instead of the S3 parquet, giving the
same datalake queries backed by the indexed `component_logs` table.

## Security analysis

- **No write path.** `readonly=1` + `allow_ddl=0` on a user Caddy forces; the
  INSERT-capable runner user is never reachable (client `X-ClickHouse-User`/key
  are stripped).
- **No user escalation / header smuggling.** Caddy overrides, not merges, the
  user header; `admin` (password in SSM) is never exposed.
- **Blast radius capped** by per-query limits + a quota, so a tailnet user
  cannot DoS CIDB.
- **Tailnet-only + attributed.** Reachable only through `tailscale serve`; every
  query is logged with `Tailscale-User-Login`.
- **No new secret on the box.** The RO user is password-less (VPC-ACL gated);
  nothing to leak from the proxy. (If a project prefers a password, Caddy can
  inject it from SSM at boot, same as the tailscale creds — a variant, not the
  default.)
- Inherits the S3 proxy's hardening posture; a `CIDB_PROXY_HARDENING.md` should
  accompany the implementation, like `S3_PROXY_HARDENING.md`.

## Alternatives considered

- **A Tailscale node on the CIDB box with the `admin` password.** Already
  possible for humans, but needs the SSM password per user and exposes a
  full-privilege user. This proposal is creds-free and read-only.
- **Native protocol (`clickhouse-client`, port 9000).** Caddy is L7/HTTP and
  cannot proxy the native TCP protocol without the `caddy-l4` plugin. HTTP
  (`8123`) covers curl / `url()` / `clickhouse-local` and the reader script;
  native is explicitly out of scope.
- **Make the runner user `readonly` and reuse it.** Rejected — runners must
  INSERT; a separate RO user is the clean split.

## Non-goals

- Writes, DDL, or admin operations through the tailnet.
- Native-protocol (`9000`) access.
- Changing how runners authenticate to CIDB.

## Open questions

- One shared `tailnet_ro` identity vs. mapping `Tailscale-User-Login` to
  per-user quotas (start with one shared RO user + a global quota).
- Whether to also expose this on a dedicated hostname (e.g.
  `praktika-cidb.<tailnet>`) instead of a `/cidb` path on the report proxy.
