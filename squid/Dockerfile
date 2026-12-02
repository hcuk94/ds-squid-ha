FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
    && apt-get install -y --no-install-recommends squid gettext-base curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY squid.conf.template /etc/squid/squid.conf.template
COPY entrypoint.sh /usr/local/bin/squid-entrypoint
RUN chmod 0755 /usr/local/bin/squid-entrypoint
EXPOSE 3128
ENTRYPOINT ["/usr/local/bin/squid-entrypoint"]
