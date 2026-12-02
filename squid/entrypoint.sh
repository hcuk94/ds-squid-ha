#!/bin/sh
set -eu
: "${SQUID_HOSTNAME:?Set SQUID_HOSTNAME in .env}"
: "${ALLOWED_PORTS:?Set ALLOWED_PORTS in .env}"
: "${SSL_PORTS:?Set SSL_PORTS in .env}"
envsubst '${SQUID_HOSTNAME} ${ALLOWED_PORTS} ${SSL_PORTS}' \
  < /etc/squid/squid.conf.template > /etc/squid/squid.conf
exec squid -N -f /etc/squid/squid.conf
