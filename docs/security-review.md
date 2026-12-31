# Brief for a security review

For whoever reviews sandboxd before strangers get access to it. The owner fills in:

| | |
| --- | --- |
| Contact, also for urgent findings | ... |
| Test server and its address | ... |
| Commit under review | ... |
| Dates | ... |

## What it is

A service that runs commands from AI agents in gVisor sandboxes, for several users who don't know each other. A user sends a
command over HTTPS and gets its output. The code that runs is chosen by users, or by whatever talked their agent into it, so
**treat all of it as hostile**.

It is small, new, and written largely by an AI (Claude). Its authors tested it. **Nobody has tried to break out of it, or into it.**

| | Lines |
| --- | ---: |
| `src/main.rs`, `src/usage.rs`: the service, Rust, no `unsafe` | 1,180 |
| `agent.py`: runs commands inside the sandbox. The attacker controls it | 140 |
| `deploy.sh`: sets up the server | 200 |
| `sandboxd.service`, `Dockerfile`, `build-rootfs.sh` | 80 |

[How it works](development.md#how-it-works) is one page with a drawing. [Why it is like this](development.md#why-it-is-like-this)
explains the odd parts.

## What we want to know

1. Can code in a sandbox get **out**: to the server, to our key, to other sandboxes?
2. Can one user reach **another user's** sandboxes, saved files or usage?
3. Can somebody **without a key** do anything at all?
4. Can one user make the service **unusable for the others**, beyond using their share?
5. **Would you let strangers use this** on a server that does nothing else? If not, what has to change first?

## Who attacks, and what is at stake

| Attacker | Has |
| --- | --- |
| A user, or whoever controls their agent | A valid key, any code in a sandbox, all parameters of the API, perhaps `allow=*` |
| Somebody on the internet | The address |

At stake: root on the server, the keys in `.env` and `users`, other users' files in `/var/lib/sandboxd/saved`, other users' running
sandboxes, and the server's good name on the internet.

**Not in question:** finding new bugs in gVisor itself, the Linux kernel or Caddy (but do say if we use them wrongly), what a user
does to their own sandbox, whoever is root on the server already, and denial of service by plain volume of traffic.

## The boundaries, as we see them

| Process | Runs as | Reads what an attacker wrote |
| --- | --- | --- |
| `sandboxd` | root with `CAP_SYS_ADMIN`, `SETUID`, `SETGID`, `SETFCAP`, in the server's namespaces | HTTP requests; answers of `agent.py`; `CONNECT` requests at the proxy socket |
| `runsc run`, one per sandbox | the same | |
| `runsc-gofer`, one per sandbox | uid 0 in a user namespace of its own, whose map is the identity | What gVisor sends it |
| `runsc-sandbox`, one per sandbox: gVisor's kernel | the same, with an empty root file system, no network, gVisor's seccomp filter | All system calls of the sandbox; the saved tar, when it starts from one |
| Commands | uid 1000 inside gVisor, no capabilities, `no_new_privs` | |
| `zstd`, `bash` (one line, to restore) | as `sandboxd` | The saved tar, compressed |

`systemd` adds `NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome`, `PrivateTmp`. There is no AppArmor profile, and no seccomp
filter for `sandboxd` itself.

## Where to look

In the order in which we worry.

**1. How we use gVisor** (`runsc()`, `spec()`, `Sandbox::start`)
- `--host-uds=open` lets the sandbox open Unix sockets of the server that are in its file system. That should only ever be
  `/run/proxy.sock`. Is there a way to others?
- `--allow-rootfs-tar-annotation`: a new sandbox reads a tar that untrusted code produced. As far as we know that happens inside
  gVisor's own filter. Is that so?
- `rootfs/` is shared by all sandboxes and lies on the server. Can anything write to it, or does something leak through it?
- Four capabilities, an identity uid map, no AppArmor: what does an attacker have who got as far as `runsc-sandbox` or
  `runsc-gofer`? Which cheap measures would hold them there?

**2. One user against another** (`auth`, `users()`, `App::get`, `App::create`, `Save::new`)
- Handlers reach a sandbox only through `App::get`, which compares the owner. Did we forget a way?
- Saves are found by user name and a name the user chose, which become a path.
- Sandboxes wait in a pool and are handed out once. Can anything of one user get into another's?

**3. What `sandboxd` reads from sandboxes** (`receive`, `deliver`, `tunnel`)
- An attacker can replace `agent.py` and send any bytes. We expect at worst that their own sandbox dies.

**4. The way out** (`tunnel`, `allowed`, `connect`, `is_public`)
- `sandboxd` connects for the sandbox to port 443 of hosts on a list. It resolves names itself, and drops private addresses.
  Which addresses did we miss, for IPv6 too? Can it be made to reach the cloud provider's internal services?

**5. Saving** (`Sandbox::save`, `write_files`, `App::end`, `App::lock`)
- Pausing, writing, replacing and ending happen at once with everything else. Bugs here lost files before. Could one hand out
  somebody's files?

**6. Using up what is shared**
- Memory, processors, disk and threads are capped per sandbox and for all together. What isn't: see below.
- Requests are limited per user, per second, at once and by size (`limit`, `Share::take`, `Taken`). Is there memory that a user can make
  `sandboxd` hold and that doesn't count?

**7. The server** (`deploy.sh`, `sandboxd.service`)
- Keys and rights of files, the firewall, Caddy's configuration, updates.

## What we know already

No need to report these, but tell us if one is worse than we think.

- **Limits on requests are per user, and not for all together.** Many users who do their worst at the same time can still use up the
  service's memory and end it for everybody. Requests with a wrong key are refused, but not counted.
- **Answers of commands count by number, not by size.** They have at most 2 MB, but a replaced `agent.py` can send 32 MB for each call.
- **A name on the list is not checked against what is behind it.** On shared CDNs an allowed name can lead to other sites. We
  compare only the name in `CONNECT`.
- **With `allow=*` or a name that leads there, a sandbox reaches the server's own public address**, like anyone on the internet.
- **Users with `any` can attack others** from the server's address, on port 443.
- **Keys are in plain text** in files that only root can read, and don't expire. There is no log of who did what.
- **Saved files are not encrypted.** All users share processors and memory, and we did nothing about side channels between them.
- **gVisor and the image are not updated by themselves.** The image comes from Docker Hub, PyPI and npm when it is built, by tag and
  not by checksum. gVisor's checksum comes from the same place as gVisor.
- **`sandboxd` runs as root**, because gVisor needs it to set up namespaces and cgroups.
- **Limits of processor time** take effect up to a minute late.

## What was tested

`tests/check.py` tries, on each change: running, reading, writing and deleting with another user's key, also with ids written
differently; names with `..` and `/`; addresses of this machine and private networks through the proxy; a full disk, too much memory,
400,000 files; interrupting at random moments; restarts in the middle of saves; whether our key is in any process of a sandbox. A
review of the code for saving, and 13 minutes of random use with restarts and crashes, found 18 problems, which are fixed.

**Not tested:** escape from a sandbox, hostile answers from `agent.py`, hostile saves, many users at once under load, anything on a real
public server.

## Where and how

- **Only on a server set up for this review**, never on the machine where sandboxd is developed: that one runs other services.
  `./deploy.sh root@test-server test.example.com` makes one in some 5 minutes, see [setup.md](setup.md#a-new-server).
- You get root on it, two or more keys, one with `any`, and this repository. Look at everything; this doesn't have to be a
  guessing game.
- The owner asks the server's provider for permission first, if the provider wants that.
- **Leave others alone:** no attacks through the proxy on systems that aren't ours, and none on the provider.
- There is no real data on the server. If you find some, or a way to anybody else's, stop and call.
- Tell us at once, not in the report, if you get out of a sandbox or to another user's files.

## What we need from you

1. Answers to the [five questions](#what-we-want-to-know), in words the owner understands without a security background.
2. For each finding: what an attacker gains, how to repeat it, where it is in the code, and the smallest fix. Worst first.
3. What you looked at and found in order, and what you had no time for.
4. A second look at the fixes.

The project prefers little code. A check for `tests/check.py` that fails until the problem is fixed is worth more to us than a long
description.
