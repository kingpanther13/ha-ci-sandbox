# Supervisor used to pass BUILD_FROM; it is accepted and ignored.
ARG BUILD_FROM
FROM eclipse-temurin:11-jdk-noble

ARG CLOUDFLARED_VERSION=2026.9.3
ARG CLOUDFLARED_SHA256=77e26d8d900e0b8469f416239d14b5f296525fdf79fee6f511ef55609e3fbac2

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bubblewrap ca-certificates curl git iproute2 iptables openssh-client openssl procps python3 \
        python3-seccomp socat tzdata util-linux \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL -o /usr/local/bin/cloudflared \
        "https://github.com/cloudflare/cloudflared/releases/download/${CLOUDFLARED_VERSION}/cloudflared-linux-amd64" \
    && echo "${CLOUDFLARED_SHA256}  /usr/local/bin/cloudflared" | sha256sum --check \
    && chmod 0755 /usr/local/bin/cloudflared

COPY runner/ /opt/runner/
COPY run.sh /run.sh
RUN chmod 0755 /run.sh /opt/runner/*.sh && python3 /opt/runner/seccomp_filter.py /opt/runner/seccomp.bpf

CMD ["/run.sh"]
