# Squid active-active proxy with automatic health-based balancing

HAProxy listens on TCP 3128 and balances connections across two Squid containers. It removes a backend from rotation when its TCP health check fails and uses the remaining healthy container. This removes the manual blue/green switch. It is still one VM, so it does not protect against host failure.

## Configure

1. Copy `.env.example` to `.env` and set `PROXY_BIND_IP` to the OVH host address that OCI clients should use. Use the private/VPN-facing address where possible.
2. Set `ALLOWED_CLIENT_NETWORKS` to the client CIDRs allowed to use the proxy. HAProxy enforces this because it is the container that sees incoming client connections.
3. Set the Squid hostname and destination ports in `.env`.
4. Add your current Squid `dstdomain` allow-list entries to `policy/allowed.squid`. It is intentionally empty, which denies all destinations.
5. Restrict inbound TCP 3128 to those trusted client networks with the OVH host firewall as well.
6. Start the stack with `docker compose up -d --build`.

Squid's `squid.conf` is generated at container start from the template and `.env`. `policy/allowed.squid` is mounted as a shared read-only directory in both containers. Squid does not automatically reread ACL contents just because the file changes.

## Allow-list updates

Update `policy/allowed.squid`, then run `./scripts/reload-allowlist.sh`. The default mode uses HAProxy's runtime socket to drain one backend at a time. A drained Squid receives no new connections, while its existing connections stay open. The script waits for them to close before recreating that container, waits for it to become healthy, then drains and recreates the other one. If one replica has no connections, it is restarted first. This preserves existing CONNECT sessions, but the script can wait indefinitely for long-lived sessions such as Guacamole to close. Pressing Ctrl-C restores the current backend to load balancing; run with `--aggressive` to use the old behavior and recreate both replicas without waiting for active connections.

The runtime socket is enabled in the HAProxy image and is available only inside the container. After pulling this change, rebuild and recreate HAProxy once with `docker compose up -d --build haproxy` before using the default script mode. This initial HAProxy container replacement will interrupt existing proxy sessions; later allow-list updates do not restart HAProxy.

HAProxy health checks are TCP checks: they verify that Squid accepts connections. They do not verify that a particular destination is allowed by the ACL. For changes that revoke access, there can be a short policy window while one Squid still has the previous ACL loaded. Existing sessions on a drained backend continue until they close, so revoked policy changes are not immediate. If immediate revocation is required, use `--aggressive` or terminate those sessions separately.

## Files to customize

- `.env`: proxy bind address, client networks, Squid hostname, allowed destination ports.
- `policy/allowed.squid`: destination domain allow-list.
- `compose.yaml`: service wiring and health-check intervals, only if you want to change the topology.
