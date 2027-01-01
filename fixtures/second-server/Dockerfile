FROM docker:28.5.1-dind AS engine
FROM debian:13.0-slim

# Take the host tools and their dependencies from one fixed Debian snapshot.
COPY --from=engine /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/
RUN rm /etc/apt/sources.list.d/debian.sources && \
    echo 'deb https://snapshot.debian.org/archive/debian/20250815T000000Z/ trixie main' > /etc/apt/sources.list && \
    apt-get -o Acquire::Retries=2 update && \
    DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=2 install -y --no-install-recommends \
        openssh-server git curl jq iptables iproute2 sudo && \
    rm -f /etc/ssh/ssh_host_* && \
    groupadd docker && useradd -m -s /bin/bash -G docker deploy && \
    echo 'deploy ALL=(ALL) NOPASSWD: ALL' > /etc/sudoers.d/deploy && \
    chmod 440 /etc/sudoers.d/deploy && \
    mkdir -p /data/coolify && cd /data/coolify && mkdir applications backups databases proxy services

COPY --from=engine /usr/local/ /usr/local/
RUN command -v dind && docker compose version && docker buildx version && dockerd --version

# Keep the host keys and the Docker data over a stop and start. Only the
# container's Unix socket serves Docker. The runner publishes no ports.
VOLUME ["/var/lib/docker"]
CMD mkdir -p /run/sshd && ssh-keygen -A && \
    /usr/sbin/sshd -p 22 -p 2222 -o AuthenticationMethods=publickey -o AuthorizedKeysFile=/etc/ssh/bench.pub && \
    exec dind dockerd --host=unix:///var/run/docker.sock --bip=10.210.0.1/24 --default-address-pool base=10.211.0.0/16,size=24
