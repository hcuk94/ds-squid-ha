#!/bin/sh
set -eu
: "${SQUID_HOSTNAME:?Set SQUID_HOSTNAME in .env}"
: "${ALLOWED_PORTS:?Set ALLOWED_PORTS in .env}"
: "${SSL_PORTS:?Set SSL_PORTS in .env}"

# Snapshot the allow-list that this Squid process will load. The monitor compares
# the current policy file with this per-container snapshot.
mkdir -p /run/squid
# A forced container stop can leave this runtime PID file behind. Each container
# runs one Squid process, so clear it before starting the replacement process.
rm -f /run/squid.pid
cp /etc/squid/policy/allowed.squid /run/squid/allowed.squid.tmp
mv /run/squid/allowed.squid.tmp /run/squid/allowed.squid
chmod 0644 /run/squid/allowed.squid
sha256sum /run/squid/allowed.squid | awk '{print $1}' > /run/squid/loaded-allowlist.sha256
chmod 0644 /run/squid/loaded-allowlist.sha256

# Squid drops privileges to the proxy user and checks that a log path's parent
# directory is writable. Relay through FIFOs in /tmp instead of /dev/stdout.
rm -f /tmp/squid-stdout /tmp/squid-stderr
mkfifo -m 0600 /tmp/squid-stdout /tmp/squid-stderr
chown proxy:proxy /tmp/squid-stdout /tmp/squid-stderr
cat /tmp/squid-stdout >&1 &
cat /tmp/squid-stderr >&2 &
envsubst '${SQUID_HOSTNAME} ${ALLOWED_PORTS} ${SSL_PORTS}' \
  < /etc/squid/squid.conf.template > /etc/squid/squid.conf
exec squid -N -f /etc/squid/squid.conf
