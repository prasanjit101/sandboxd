#!/bin/bash
# Rebuilds ./rootfs. Restart the sandboxd service afterwards: running sandboxes still use the old one, which is deleted here.
set -euo pipefail
cd "$(dirname "$0")"

# The legacy builder, because BuildKit would keep a copy of every layer in its build cache.
export DOCKER_BUILDKIT=0
trap 'docker rm -f sandboxd-rootfs; docker rmi -f sandboxd-rootfs; docker rmi node:26-trixie-slim' EXIT
docker build --pull --force-rm -t sandboxd-rootfs - < Dockerfile
docker create --name sandboxd-rootfs sandboxd-rootfs

rm -rf rootfs.new rootfs.old
mkdir rootfs.new
docker export sandboxd-rootfs | tar -xp --numeric-owner -C rootfs.new

[ ! -e rootfs ] || mv rootfs rootfs.old
mv rootfs.new rootfs
rm -rf rootfs.old
