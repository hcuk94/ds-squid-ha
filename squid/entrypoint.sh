#!/bin/sh
set -eu
: "${SQUID_HOSTNAME:?Set SQUID_HOSTNAME in .env}"
: "${ALLOWED_PORTS:?Set ALLOWED_PORTS in .env}"
: "${SSL_PORTS:?Set SSL_PORTS in .env}"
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
