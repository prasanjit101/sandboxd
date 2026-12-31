#!/bin/bash
# Sets up sandboxd on a fresh Ubuntu 26.04 server, or updates it there. Can be repeated at any time.
#   ./deploy.sh root@new-server sandboxes.example.com
set -euo pipefail
cd "$(dirname "$0")"

die() { echo "deploy.sh: $*" >&2; exit 1; }

[ $# = 2 ] || die "usage: $0 root@new-server sandboxes.example.com"
target=$1 domain=$2
[[ $domain =~ ^[a-z0-9-]+(\.[a-z0-9-]+)+$ ]] || die "$domain is not a domain name"
[ -z "$(find src agent.py packages.txt -type f -newer target/release/sandboxd)" ] ||
    die "the source is newer than the binary, run cargo build --release first"

exec 8<deploy.sh
flock -n 8 || die "it is already running"

tmp=$(mktemp -d)
ssh=(ssh -o ControlMaster=auto -o "ControlPath=$tmp/ssh" -o ControlPersist=60 -o ServerAliveInterval=15)
finish() {
    status=$?
    "${ssh[@]}" -O exit "$target" 2>/dev/null || true
    rm -rf "$tmp"
    [ $status = 0 ] || [ -z "${step-}" ] || echo "deploy.sh: failed at: $step. It can be run again" >&2
}
trap finish EXIT

# Runs one of the functions below on the target. They go on there if the connection is lost,
# so the next run has to wait for them.
on_target() {
    "${ssh[@]}" "$target" "set -euo pipefail
        exec 9>/run/sandboxd-deploy.lock
        flock -n 9 || { echo 'Waiting for an earlier run to finish there'; flock 9; }
        $(declare -f); $(printf '%q ' "$@")"
}

# In plain sh: it may be any system. Prints what is wrong.
check() {
    . /etc/os-release
    [ "$ID $VERSION_ID" = "ubuntu 26.04" ] || echo "it runs $PRETTY_NAME, not Ubuntu 26.04"
    [ "$(uname -m)" = x86_64 ] || echo "it is $(uname -m), not x86-64"
    [ -d /run/systemd/system ] || echo "it doesn't run systemd"
    [ "$(stat -fc %T /sys/fs/cgroup)" = cgroup2fs ] || echo "it has no cgroup v2"
    [ "$(id -u)" = 0 ] || echo "$(id -un) isn't root"
    [ "$(cat /etc/machine-id)" != "$1" ] || echo "it is this machine"
}

# Waits until sandboxd asks for a key there. -k: a name in .localhost has no real certificate,
# and for others Caddy doesn't answer at all until it has one.
answers() {
    for _ in {1..90}; do
        [ "$(curl -sko /dev/null -w '%{http_code}' "$@")" != 401 ] || return 0
        sleep 1
    done
    return 1
}

prepare() {
    export DEBIAN_FRONTEND=noninteractive
    ! command -v cloud-init >/dev/null || cloud-init status --wait >/dev/null || true
    # These two don't wait for a lock, and a new server is often busy updating itself.
    # The first repairs what a run that was cut off left behind.
    tries=0
    until dpkg --force-confold --configure -a && apt-get -qq update; do
        [ $((tries += 1)) -lt 60 ] || return 1
        echo "Trying apt again in 10 seconds"
        sleep 10
    done
    # confold: or a new version of caddy asks what to do with our Caddyfile
    apt-get -qqy -o DPkg::Lock::Timeout=600 -o Dpkg::Options::=--force-confold install \
        zstd caddy ufw rsync python3 curl ca-certificates unattended-upgrades >/dev/null

    set -- $SSH_CONNECTION # the fourth is the port sshd has here, whatever a router in between makes of it
    ufw default deny incoming >/dev/null
    for port in "$4" 80 443; do
        ufw allow "$port/tcp" >/dev/null
    done
    ufw --force enable >/dev/null
}

switch() {
    trap '' PIPE # so that it still gets to the start if the connection is lost
    cd /opt/services/sandboxd
    rm -rf .old
    mkdir .old
    [ -x .new/target/release/sandboxd ]
    [ ! -e /etc/systemd/system/sandboxd.service ] || systemctl stop sandboxd
    for new in .new/*; do
        [ ! -e "${new#.new/}" ] || mv "${new#.new/}" .old/
        mv "$new" .
    done

    # Measured now, as the sandboxes that ran had their disks on it. /var/lib/sandboxd isn't there at first.
    disk=$( (df -BM --output=avail /var/lib /var/lib/sandboxd 2>/dev/null || true) | tail -1 | tr -dc 0-9)
    memory=$(($(awk '/^MemTotal/ {print $2}' /proc/meminfo) * 85 / 100 / 1024))
    n=$((memory * 3 / 1024)) # of 1 GB each: three times what there is, as hardly any use all of theirs at once
    [ $n -le $((disk * 6 / 10 / 2048)) ] || n=$((disk * 6 / 10 / 2048))
    per_sandbox=$((n > 16 ? n * 512 : 8192)) # as in sandboxd.service, which is for 16
    mkdir -p /etc/systemd/system/sandboxd.service.d
    cat >/etc/systemd/system/sandboxd.service.d/limits.conf <<EOF
# Written by deploy.sh for this machine, overwritten by the next run
[Service]
MemoryHigh=$((memory - 50))M
MemoryMax=${memory}M
CPUQuota=$(($(nproc) * 90))%
TasksMax=$per_sandbox
LimitNOFILE=$per_sandbox
EOF
    (
        umask 077
        touch .env
        awk '!/^SANDBOXD_MAX=/' .env >.env.new
        grep -q '^SANDBOXD_TOKEN=' .env.new ||
            echo "SANDBOXD_TOKEN=$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')" >>.env.new
        echo "SANDBOXD_MAX=$n" >>.env.new
        mv .env.new .env
    )
    systemctl enable -q "$PWD/sandboxd.service"
    systemctl daemon-reload
    systemctl start sandboxd

    rm -rf .old .new
    answers http://127.0.0.1:8030/sandboxes || { journalctl -u sandboxd -n 20 --no-pager; return 1; }
    echo "Up to $n sandboxes at once, $memory MB of memory for all together"
    [ $n -ge 8 ] || echo "That is too few for tests/check.py, which needs 8. Take a server with 4 GB of memory and 30 GB of free disk"
}

run_check() { /opt/services/sandboxd/tests/check.py; }

publish() {
    cd /etc/caddy
    cat >Caddyfile.new <<EOF
# Written by sandboxd's deploy.sh, overwritten by the next run
{
	servers {
		protocols h1 h2 # HTTP/3 would need UDP through the firewall
	}
}

$1 {
	request_body {
		max_size 17MB
	}
	# There is no time limit unless one is set. Don't set flush_interval -1:
	# then a client that hangs up no longer stops its command.
	reverse_proxy 127.0.0.1:8030
}
EOF
    stock=$(dpkg-query -Wf '${Conffiles}' caddy | awk '$1 == "/etc/caddy/Caddyfile" {print $2}')
    if [ -e Caddyfile ] && ! cmp -s Caddyfile Caddyfile.new && [ "$(md5sum <Caddyfile | cut -d' ' -f1)" != "$stock" ]; then
        old=Caddyfile.$(date +%F-%H%M%S)
        cp -a Caddyfile "$old"
        echo "/etc/caddy/Caddyfile had other content. It is replaced, the old one is now $old"
    fi
    mv Caddyfile.new Caddyfile
    systemctl enable -q --now caddy
    systemctl reload caddy

    echo "Open to the internet: $(ufw status | awk '/ALLOW/ && !/v6/ {print $1}' | xargs)"
    answers --resolve "$1:443:127.0.0.1" "https://$1/sandboxes" || {
        echo "sandboxd runs, but https://$1 doesn't answer. Does the name point to this server, and does the provider"
        echo "let ports 80 and 443 through? Caddy keeps trying to get a certificate: journalctl -u caddy"
        return 1
    }
}

problems=$("${ssh[@]}" "$target" "$(declare -f check); check $(cat /etc/machine-id)")
[ -z "$problems" ] || die "can't use $target: $problems"

step() { step=$1; echo "$1"; }
step "Installing packages"
on_target prepare
step "Copying"
# -c: the files of gVisor all have the same date. What hasn't changed is linked, not copied.
rsync -aHRcz --numeric-ids --delete --mkpath --exclude='/python/**__pycache__' -e "${ssh[*]}" \
    --link-dest=/opt/services/sandboxd \
    target/release/sandboxd gvisor rootfs sandboxd.service python tests/check.py README.md docs \
    "$target:/opt/services/sandboxd/.new/"
step "Starting"
on_target switch
step "Testing (takes a few minutes)"
on_target run_check
step "Setting up HTTPS"
on_target publish "$domain"

cat <<EOF

sandboxd runs at https://$domain
Its key is SANDBOXD_TOKEN in /opt/services/sandboxd/.env on the server.
To add a user, who may have 3 sandboxes at once, internet access to package registries, and 20 hours of
processor time a month:

  ssh $target 'key=\$(head -c 32 /dev/urandom | od -An -tx1 | tr -d " \n"); umask 077
    echo "alice 3 packages 20 \$key" >>/opt/services/sandboxd/users; echo "\$key"'
EOF
