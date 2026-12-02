#!/bin/sh
set -eu
: "${SQUID_HOSTNAME:?Set SQUID_HOSTNAME in .env}"
: "${ALLOWED_PORTS:?Set ALLOWED_PORTS in .env}"
: "${SSL_PORTS:?Set SSL_PORTS in .env}"
# Squid drops privileges to the proxy user, which cannot open /dev/stdout or
# /dev/stderr directly because /dev is not writable. Put the log paths in /tmp
# (writable by proxy) and point them at the container's inherited log FDs.
ln -sf /proc/self/fd/1 /tmp/squid-stdout
ln -sf /proc/self/fd/2 /tmp/squid-stderr
envsubst '${SQUID_HOSTNAME} ${ALLOWED_PORTS} ${SSL_PORTS}' \
  < /etc/squid/squid.conf.template > /etc/squid/squid.conf
exec squid -N -f /etc/squid/squid.conf
