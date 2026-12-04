FROM docker:cli
RUN apk add --no-cache python3
COPY allowlist-monitor.py /usr/local/bin/allowlist-monitor
RUN chmod 0755 /usr/local/bin/allowlist-monitor
ENTRYPOINT ["python3", "/usr/local/bin/allowlist-monitor"]
