# Supervisor used to pass BUILD_FROM; it is accepted and ignored so older
# Supervisors can still build this image.
ARG BUILD_FROM
FROM eclipse-temurin:11-jdk-noble

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        socat iproute2 util-linux jq curl ca-certificates python3 procps \
    && rm -rf /var/lib/apt/lists/*

COPY run.sh inner.sh instances.py supervisor.py /
# One unprivileged user per instance; the common group lets instances share a socket in /run/sb/shared.
RUN chmod +x /run.sh /inner.sh \
    && groupadd --gid 20000 apps \
    && for n in 1 2 3 4 5 6 7 8; do useradd --uid "2000$n" --user-group --groups apps --home-dir /data/work --no-create-home "app$n"; done

CMD ["/run.sh"]
