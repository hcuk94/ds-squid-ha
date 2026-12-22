# Squid active-active proxy with automatic allow-list generations

HAProxy accepts TCP on port 3128 and balances connections across the active pair of Squid containers. Squid containers are immutable policy generations. After an allow-list edit, the monitor starts and health-checks a new pair before cutting traffic over. It drains the previous generation while its established CONNECT tunnels finish, then removes those containers when their connection count reaches zero.

There are always two Squid containers eligible for new traffic after a successful rollout. Older generations can remain alive for existing sessions, so the total can temporarily exceed two. The monitor enforces a hard limit of ten Squid containers. To make room for a new pair, it terminates the oldest non-active containers first, even if they still have sessions. This is the bounded-resource fallback.

This remains a single-VM design and does not protect against host failure.

## Configure

1. Copy .env.example to .env and set PROXY_BIND_IP to the OVH host address OCI clients should use. Use the private/VPN-facing address where possible.
2. Set ALLOWED_CLIENT_NETWORKS to the client CIDRs allowed to use the proxy. HAProxy enforces this because it receives client connections.
3. Set SQUID_HOSTNAME, ALLOWED_PORTS, and SSL_PORTS in .env. Set `SQUID_DNS_SERVERS` to space-separated resolver IP addresses if generated Squid containers need specific DNS servers; leave it blank to use Docker's default. After changing this setting, recreate the monitor; it will roll out a new generation with the new DNS configuration and let existing sessions drain.
4. Optionally set `SQUID_HEALTH_PROBE_URL` to an HTTP(S) endpoint on a DNS hostname you control and already permit in the allow-list. Use a stable, unauthenticated endpoint returning HTTP 2xx directly (HTTPS recommended); do not include credentials. Recreate the monitor after changing the setting. Leave it blank for legacy local/TCP checks only.
5. Add your current Squid dstdomain allow-list entries to policy/allowed.squid. It is intentionally empty, which denies all destinations.
6. Restrict inbound TCP 3128 to those trusted client networks with the host firewall as well.

Start the stack:

```bash
docker compose up -d --build haproxy allowlist-monitor
```

On startup, the allow-list monitor builds the Squid image from `./squid` before it starts a generation. The monitor has read-only access to that build context and uses the host Docker socket to build and launch Squid containers.

## Migrating from the fixed squid-a/squid-b setup

The HAProxy configuration changes from two fixed servers to ten runtime server slots. Recreating HAProxy for this migration will interrupt existing proxy sessions once. Schedule that first deployment accordingly.

Rebuild the monitor and HAProxy and let the monitor build the Squid image:

```bash
docker compose stop allowlist-monitor
docker compose up -d --build haproxy allowlist-monitor
```

On this first migration, do not use `--remove-orphans`: the monitor can discover and adopt the existing squid-a and squid-b containers by their Compose labels, then retire them normally. Once the monitor removes them, they are no longer recreated as fixed services.

## Automatic allow-list updates

Each Squid container snapshots policy/allowed.squid at startup and records the loaded SHA-256 digest inside the container. The monitor compares this digest with the current file.

For each new policy digest, the previous active pair continues serving requests under its current policy while the candidate pair starts. The monitor then:

1. Starts two containers with that exact policy snapshot.
2. Registers them in HAProxy's preallocated server slots and waits for Squid health checks. If `SQUID_HEALTH_PROBE_URL` is set, each candidate must also forward a request through its own proxy and return 2xx, including a repeat immediately before cutover. DNS, ACL, TLS, network, timeout, redirect, and non-2xx failures prevent cutover; the prior pair remains active. No allow-list rules are added automatically.
3. Drains the prior active pair from new assignments, then enables the new pair.
4. Keeps older Squid containers until their HAProxy connection count reaches zero, then removes them.

The cutover drains the old pair before enabling the new pair, so a new connection can be briefly refused during the state switch. Until the candidate pair is healthy, new requests continue to use the previous policy. Existing CONNECT sessions remain attached to their old Squid container.

If the stack reaches ten Squid containers before another pair can be started, the monitor removes the oldest non-active containers to free slots. Those sessions are forcibly terminated. It logs the container and the active-session count before removal. The current active pair is preserved during normal capacity cleanup.

The monitor checks every five seconds by default. Set ALLOWLIST_MONITOR_INTERVAL_SECONDS in .env to change that interval. The monitor has access to /var/run/docker.sock, which grants control over the host Docker daemon; keep this service and project within the trusted host environment.

The manual script is now a convenience wrapper. Allow-list edits need no script invocation. Use `./scripts/reload-allowlist.sh --aggressive` to build a fresh pair even when the digest is unchanged, then terminate all older generations after cutover.

## Monitoring and maintenance

```bash
docker compose logs -f allowlist-monitor
docker compose exec -T haproxy sh -c 'printf "show stat\\n" | socat - UNIX-CONNECT:/tmp/haproxy-admin.sock'
docker ps --filter label=ds-squid-ha.managed=true
```

The optional end-to-end admission probe does not alter active-container health or HAProxy traffic balancing. It is used during generation rollout and recovery/adoption. Existing generations are not replaced just by setting the URL; use the next allow-list change or `./scripts/reload-allowlist.sh --aggressive` if intentional replacement is needed (aggressive mode interrupts older sessions after cutover).

HAProxy health checks are TCP checks: they verify that Squid accepts connections. They do not verify that a particular destination is allowed by the ACL. Existing CONNECT sessions continue through their old policy while their container drains, unless the ten-container limit or aggressive mode terminates them. Use an immediate forced cleanup only when that interruption is acceptable.

## Files to customize

- .env: proxy bind address, client networks, Squid hostname, allowed destination ports, optional Squid DNS servers, and monitor polling interval.
- policy/allowed.squid: destination domain allow-list.
- compose.yaml: service wiring, generation state volume, and health-check settings.
