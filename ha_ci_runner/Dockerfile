# Supervisor used to pass BUILD_FROM; it is accepted and ignored.
ARG BUILD_FROM
FROM eclipse-temurin:11-jdk-noble

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bubblewrap ca-certificates curl git iproute2 iptables openssh-client openssl procps python3 python3-pip \
        python3-seccomp socat tzdata util-linux \
    && rm -rf /var/lib/apt/lists/*

COPY runner/ /opt/runner/
COPY run.sh /run.sh
RUN chmod 0755 /run.sh /opt/runner/*.sh && python3 /opt/runner/seccomp_filter.py /opt/runner/seccomp.bpf

CMD ["/run.sh"]
