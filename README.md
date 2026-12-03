# Squid active-active proxy with automatic health-based balancing

HAProxy listens on TCP 3128 and balances connections across two Squid containers. It removes a backend from rotation when its TCP health check fails and uses the remaining healthy container. This removes the manual blue/green switch. It is still one VM, so it does not protect against host failure.

## Configure

1. Copy .env.example to .env and set PROXY_BIND_IP to the OVH host address that OCI clients should use. Use the private/VPN-facing address where possible.
2. Set ALLOWED_CLIENT_NETWORKS to the client CIDRs allowed to use the proxy. HAProxy enforces this because it is the container that sees incoming client connections.
3. Set the Squid hostname and destination ports in .env.
4. Add your current Squid dstdomain allow-list entries to policy/allowed.squid. It is intentionally empty, which denies all destinations.
5. Restrict inbound TCP 3128 to those trusted client networks with the OVH host firewall as well.
6. Start the stack with docker compose up -d --build.

Squid snapshots policy/allowed.squid at startup into /run/squid/allowed.squid and records its SHA-256 digest in /run/squid/loaded-allowlist.sha256. This is the exact policy file loaded by that Squid process; both locations are inside the container and are not bind-mounted.

## Automatic allow-list updates

The allowlist-monitor service compares the current policy file with each running Squid container's loaded digest. When it detects a change, it drains one stale backend from new HAProxy assignments, waits for its existing connections to close, restarts it, and waits for it to become healthy before returning it to service. It then handles the other Squid. If one stale replica has fewer connections, including zero, it is handled first. The interval is controlled by ALLOWLIST_MONITOR_INTERVAL_SECONDS in .env and defaults to 5 seconds.

Existing CONNECT sessions remain open while their backend is drained. The monitor may wait indefinitely for long-lived sessions such as Guacamole. The monitor container has access to /var/run/docker.sock so it can restart the Squid containers; access to this socket grants control over the host Docker daemon, so keep the monitor and Compose project within the trusted host environment.

The first deployment of this monitor requires rebuilding the Squid and HAProxy images with docker compose up -d --build. Replacing those containers can interrupt existing proxy sessions. Once deployed, allow-list edits are applied automatically without restarting HAProxy.

The manual scripts/reload-allowlist.sh remains available for controlled maintenance. Stop allowlist-monitor before running that script to prevent two controllers from operating on the Squid backends at the same time. Its --aggressive option recreates replicas without waiting for active connections.

HAProxy health checks are TCP checks: they verify that Squid accepts connections. They do not verify that a particular destination is allowed by the ACL. For changes that revoke access, a policy window exists until both replicas have loaded the new file, and existing sessions on a drained backend continue until they close. Use the aggressive script mode or terminate those sessions separately if immediate revocation is required.

## Files to customize

- .env: proxy bind address, client networks, Squid hostname, allowed destination ports, and monitor polling interval.
- policy/allowed.squid: destination domain allow-list.
- compose.yaml: service wiring and health-check intervals, only if you want to change the topology.
