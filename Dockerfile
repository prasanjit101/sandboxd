FROM node:26-trixie-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      python3 python3-pip python3-venv git curl ripgrep jq unzip procps tini socat ca-certificates xz-utils tmux python3-pytest gcc g++ libc6-dev make \
 && pip install --no-cache-dir --break-system-packages uv \
 && npm install -g pnpm yarn --force && npm cache clean --force \
 # there is no SSH out
 && git config --system url.https://github.com/.insteadOf git@github.com: \
 && git config --system --add url.https://github.com/.insteadOf ssh://git@github.com/ \
 # the base image already has uid 1000, as "node"
 && usermod -l user -d /home/user -m node \
 && groupmod -n user node \
 # the rootfs is unpacked on the host, where these would be real setuid-root programs nobody patches
 && find / -xdev -type f -perm /6000 -exec chmod a-s {} + \
 && rm -rf /var/lib/apt/lists/* /var/cache/* /var/log/* /tmp/* \
 # gVisor mounts a tmpfs over an empty /tmp, which would count as the sandbox's memory
 && touch /tmp/.on-disk \
 # sandboxd mounts its proxy here
 && touch /run/proxy.sock
