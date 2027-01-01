FROM docker:28.5.1-dind AS engine
FROM debian:13.0-slim

# Take the host tools and their dependencies from one fixed Debian snapshot.
COPY --from=engine /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/
RUN test "$(dpkg --print-architecture)" = amd64 && \
    echo 'deb https://snapshot.debian.org/archive/debian/20250815T000000Z/ trixie main' > /etc/apt/sources.list && \
    printf '%s\n' 'Dir::Etc::sourceparts "-";' 'Acquire::Retries "2";' \
        'Acquire::https::CaInfo "/etc/ssl/certs/ca-certificates.crt";' > /etc/apt/apt.conf.d/99snapshot
RUN apt-get update --error-on=any
RUN DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends openssh-server git curl jq iptables iproute2 sudo
RUN rm -f /etc/ssh/ssh_host_* && \
    groupadd -f docker && useradd -m -s /bin/bash -G docker deploy && \
    echo 'deploy ALL=(ALL) NOPASSWD: ALL' > /etc/sudoers.d/deploy && \
    chmod 440 /etc/sudoers.d/deploy && \
    mkdir -p /data/coolify && cd /data/coolify && mkdir applications backups databases proxy services

COPY --from=engine /usr/local/ /usr/local/
RUN command -v dind && docker compose version && docker buildx version && dockerd --version && containerd --version && runc --version

# Keep the host keys and the Docker data over a stop and start. Only the
# container's Unix socket serves Docker. SSH stays on the runner's bridge.
VOLUME ["/var/lib/docker"]
CMD mkdir -p /run/sshd && ssh-keygen -A && \
    /usr/sbin/sshd -p 22 -p 2222 -o AuthenticationMethods=publickey -o AuthorizedKeysFile=/etc/ssh/bench.pub && \
    exec dind dockerd --host=unix:///var/run/docker.sock --bip=10.210.0.1/24 --default-address-pool base=10.211.0.0/16,size=24
