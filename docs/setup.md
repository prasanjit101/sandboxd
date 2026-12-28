# Setting up and running sandboxd

- [A new server](#a-new-server)
- [Keys for other people](#keys-for-other-people)
- [Who used how much](#who-used-how-much)
- [Change limits](#change-limits)
- [Update](#update)
- [Back up and move](#back-up-and-move)
- [Look after it](#look-after-it)
- [Before you let strangers in](#before-you-let-strangers-in)

## A new server

You need

- a server with **Ubuntu 26.04 on x86-64**, at least 4 GB of memory and 30 GB of free disk. It needs no hardware
  virtualization, so cheap cloud servers will do. Nothing else should run on it.
- to reach it **as root over SSH**. Some providers only let you in as `ubuntu`, then allow root first.
- a **domain name** that already points to it. If it has an AAAA record, that has to point there too. Put no proxy such as
  Cloudflare in front: these cut long commands off.
- ports **22, 80 and 443 open** in the provider's firewall, if there is one. Caddy needs 80 and 443 to get a certificate.

Run this on the machine where sandboxd is developed:

```sh
cargo build --release
./deploy.sh root@new-server sandboxes.example.com
```

It copies the finished program, so the server needs no compiler and no Docker. Then it

- installs zstd, Caddy, a firewall (only SSH, 80 and 443 are open) and automatic security updates,
- makes a key, in `/opt/services/sandboxd/.env` there,
- fits the limits to the machine: 85% of its memory for all sandboxes together, and as many sandboxes as that and
  60% of the free disk allow,
- puts it behind HTTPS, runs `tests/check.py` and tells you the address.

It never copies your own key, users or saves. HTTPS comes last, so nothing is public before the tests have passed. This takes
about 5 minutes, and as long as 360 MB take to upload. Repeat it at any time, also if it was interrupted.

**It was tested with a fresh Ubuntu in a container, not yet on a real server.** On the first one, look at these: does HTTPS
have a real certificate, does a command of an hour go through, is everything back after `reboot`?

| It says | |
| --- | --- |
| `can't use ...` | The reason is next to it: another Ubuntu, not root, ... |
| `Trying apt again in 10 seconds` | A new server is updating itself. It waits up to 10 minutes |
| `sandboxd runs, but https://... doesn't answer` | The name doesn't point there yet, or a port is closed. Caddy goes on trying by itself |
| `That is too few for tests/check.py` | The server is too small for the tests, which need 8 sandboxes. sandboxd itself runs |

### On a machine that runs other things

As on the one where it is developed: follow [From nothing](development.md#from-nothing). sandboxd then listens on
`127.0.0.1:8030` only, and `sandboxd.service` caps it at 2.5 GB of memory and 2.5 processors. From another machine use it
through SSH: `ssh -NL 8030:127.0.0.1:8030 root@server`.

## Keys for other people

The key in `.env` is yours. It may do everything and sees everybody's usage. Others get theirs with a line in `users`:

```sh
cd /opt/services/sandboxd; touch users; chmod 600 users
echo "alice 3 packages 20 $(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')" >> users
```

| | |
| --- | --- |
| `alice` | Name: letters, digits, `-` and `_`. Saves and usage belong to it, so don't give it to somebody else later |
| `3` | How many sandboxes at once |
| `packages` | What `allow` they may use: `none`, `packages` or `any` |
| `20` | Hours of processor time a month (UTC), or `inf`. Ordinary agents use little: 200 sandboxes of sandboxd's own tests took 0.2 |
| the rest | Their key, at least 32 characters. Send it over a safe channel, with the address |

Changes count at once, without a restart. Nobody sees or reaches the sandboxes and saves of others.

Who has used up their hours gets no new sandbox, and those that run are saved and ended within a minute. If one can't be saved,
what changed since its last save is lost. The files are there again when the next month starts or you raise the number.

**Stop somebody at once:** set their hours to `0`.
**Take a key away:** do that first, wait a minute, then delete the line.
**Delete all of somebody's data:** after that, `rm -r /var/lib/sandboxd/saved/alice`.
**Replace your own key:** change it in `.env`. That counts at once too.

## Who used how much

```sh
cd /opt/services/sandboxd
SANDBOXD_TOKEN=$(sed -n s/^SANDBOXD_TOKEN=//p .env) python3 python/sandboxd.py            # this month
SANDBOXD_TOKEN=$(sed -n s/^SANDBOXD_TOKEN=//p .env) python3 python/sandboxd.py 2026-12    # another one
```

By user: sandboxes started, hours they existed, hours of processor time, gigabytes sent and received, and gigabytes saved
times hours. Much processor time for few sandboxes can mean somebody is mining.

The details by day are in `/var/lib/sandboxd/usage/<day>.json` (UTC), written every minute. `check-alice` and `check-bob`
are test users of `tests/check.py`, as is `check-carol`.

## Change limits

| What | Where | Then |
| --- | --- | --- |
| Sandboxes at once | `SANDBOXD_MAX` in `.env`. Times 2 GB should fit on the disk | restart |
| Memory and processors for all together | `/etc/systemd/system/sandboxd.service.d/limits.conf`, or `sandboxd.service` without deploy.sh | `systemctl daemon-reload`, restart |
| Memory, disk and saves per sandbox or user | The constants at the top of `src/main.rs` | build, [update](#update) |
| What `allow=packages` reaches | `packages.txt` | build, update |
| What is installed in a sandbox | `Dockerfile` | `./build-rootfs.sh`, update |

`deploy.sh` writes `SANDBOXD_MAX` and `limits.conf` anew each time. Keep `MemoryHigh` just below `MemoryMax`: between the two
everything crawls.

## Update

On a server set up with `deploy.sh`, run it again: it is away for a few seconds, longer if there is much to save. The tests
at the end need 8 free sandboxes, on a busy server they can fail with 429 or 503 although all is well.
On the development machine:

```sh
cargo build --release && systemctl daemon-reload && systemctl restart sandboxd && tests/check.py
```

A restart saves named sandboxes first, that can take minutes with many large ones. They go on with their files when they are
used next. Sandboxes without a name are lost, and running programs too, so tell your users.

Ubuntu installs security updates itself, and may restart sandboxd for that. A new kernel only counts after a `reboot`, which
nothing does for you. Caddy comes from Ubuntu's `universe`, where fixes can be late without
[Ubuntu Pro](https://ubuntu.com/pro) (free for a few machines). **gVisor doesn't update itself**, and it is what keeps sandboxes in. [Update it](development.md#update-gvisor)
every month or so, and at once when a [security problem](https://github.com/gvisor/gvisor/security/advisories) is published.

## Back up and move

Everything worth keeping:

| | |
| --- | --- |
| `/var/lib/sandboxd/saved` | The files of named sandboxes, one `.tar.zst` per name in a folder per user |
| `/var/lib/sandboxd/usage` | Who used how much |
| `/opt/services/sandboxd/.env`, `users` | The keys. Keep these copies as safe as the server |

They can be copied while sandboxd runs, for example to a bucket every night with rclone:

```sh
rclone sync /var/lib/sandboxd/saved bucket:sandboxd/saved --exclude '*.tmp'
```

To move to another server, or to restore: stop sandboxd there, copy these to the same places (owner root), start it.
After copying `.env` run `deploy.sh` again, as `SANDBOXD_MAX` in it is for the old machine.
**Never unpack saves as root.** What is in them was written by untrusted code. sandboxd only opens them inside gVisor.

## Look after it

```sh
systemctl status sandboxd             # running? memory, processes
journalctl -u sandboxd -n 50          # what went wrong: failed saves, sandboxes that didn't start
df -h /var/lib/sandboxd               # room for disks and saves?
/opt/services/sandboxd/tests/check.py # does everything work? two to four minutes, next to normal use
```

`The kernel OOM killer killed some processes in this unit` in the journal is normal: a sandbox used more than 512 MB.

| Problem | Reason |
| --- | --- |
| `no sandbox came free in 5 s` | All are in use, or none can start: see the journal. Crashed clients hold theirs until it expires |
| It doesn't start: `SANDBOXD_TOKEN needs at least 32 characters` | `.env` is missing or empty |
| `starting a sandbox: no answer from the agent` | Often `rootfs/` or `gvisor/` is missing or incomplete: build or deploy again |
| Everything is slow | Many busy sandboxes share the processors: `systemd-cgtop`. Or the machine swaps: `free -m` |
| HTTPS doesn't work | Does the name point to this server, are 80 and 443 open at the provider? `journalctl -u caddy` |

## Before you let strangers in

- **A server of its own.** If somebody breaks out of a sandbox, they are root on that server.
- **A security review by someone else.** Isolation comes from gVisor, which is made for this and widely used for it. But the
  service around it is new, runs as root, and so far only its authors have tested it. Nobody has tried to break out.
  There is a [brief for the reviewer](security-review.md).
- **Decide what they may reach.** `any` lets them attack others from your address. Start with `packages`.
- **Give few hours of processor time at first,** and look at the usage. Free computers attract miners within days.
- **Say what happens with their data,** and delete it when they ask. You need terms of use and an address for complaints.
- **There is no limit on requests per second,** and one server has no replacement when it fails.
