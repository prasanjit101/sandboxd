# Developing sandboxd

- [How it works](#how-it-works)
- [Files](#files)
- [From nothing](#from-nothing)
- [Change something](#change-something)
- [Tests](#tests)
- [Speed](#speed)
- [Why it is like this](#why-it-is-like-this)
- [Left out on purpose](#left-out-on-purpose)

## How it works

```
 agent ──HTTP──> sandboxd (Rust, one process, root with 4 capabilities)
                   │  stdin/stdout of `runsc run`, one per sandbox      │ proxy.sock, the only way out
                   ▼                                                    │
        ┌─ gVisor sandbox ─────────────────────────────────┐            │
        │ tini ─ agent.py ─ bash, python, ...              │            │
        │              └─ socat 127.0.0.1:3128 ────────────┼────────────┘──> allowed hosts, port 443
        │ files: rootfs/ (read only) + a layer on disk     │
        └──────────────────────────────────────────────────┘
          cgroup: 1 GB, 2 CPUs, 1024 threads
```

**A call.** `exec` sends a message to `agent.py` in the sandbox: a frame of JSON and one of raw bytes, each with its length in
front. `agent.py` starts the command with its output in files, and answers with the id of the message when it has ended.
Many can run at once. If the client hangs up, sandboxd sends `stop`.

**Creating.** `fill()` keeps two sandboxes ready, so creating one means handing it out. One with saved files has to be started
for that, which takes 0.2 s and more.

**Saving.** `runsc pause`, then `runsc tar rootfs-upper | zstd` into a temporary file, which replaces the last save once it is
complete. To restore, `runsc run` reads that tar from a pipe. `tend()` looks every 5 seconds what has expired or has to be saved.

**Ending.** Every sandbox leaves through `App::retire`, which counts its usage. Named ones go through `App::end`, which saves first.
On SIGTERM `save_all_at_the_end` does this for all, and only then systemd kills the rest.

**Users.** `auth` finds the key's owner. Handlers get at a sandbox only through `App::get`, which checks that owner.

## Files

| | |
| --- | --- |
| `src/main.rs` | The service. Limits are constants at the top |
| `src/usage.rs` | Counts who used how much |
| `agent.py` | Runs commands inside each sandbox. Compiled into the binary |
| `packages.txt` | The domains behind `allow=packages`. Compiled into the binary |
| `python/` | The client, the Deep Agents backend and the Hermes plugin |
| `Dockerfile`, `build-rootfs.sh` | What is installed in a sandbox. Docker is only used to build `rootfs/` |
| `gvisor/` | gVisor, as released |
| `sandboxd.service` | The service for systemd, with caps for all sandboxes together |
| `deploy.sh` | Sets up or updates a server, see [setup.md](setup.md#a-new-server) |
| `tests/` | See [Tests](#tests) |
| `.env`, `users` | Keys. Never commit or copy them |

At runtime: `/run/sandboxd` (gone after a stop) and `/var/lib/sandboxd` with `saved/` and `usage/`.

## From nothing

On Ubuntu 26.04, with a recent Rust (1.96 works), a C compiler, Docker, zstd and Python 3:

```sh
cd /opt/services/sandboxd        # the path is fixed, see HOME in main.rs
mkdir gvisor; cd gvisor
U=https://storage.googleapis.com/gvisor/releases/release/20261228.0/x86_64
curl -fsSLO $U/gvisor.tar.zstd; curl -fsSLO $U/gvisor.tar.zstd.sha512; sha512sum -c gvisor.tar.zstd.sha512
tar --zstd -xf gvisor.tar.zstd; rm gvisor.tar.zstd*; cd ..

./build-rootfs.sh
cargo build --release
(umask 077; echo "SANDBOXD_TOKEN=$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')" > .env)
systemctl enable --now $PWD/sandboxd.service
tests/check.py
```

## Change something

After any change to `src/`, `agent.py` or `packages.txt`:

```sh
cargo build --release && systemctl restart sandboxd && tests/check.py
```

This restarts the service for everybody who uses it. Files in `python/` need no build. When the checks pass, commit. The
repository is public on GitHub; `.gitignore` keeps keys and everything built out of it.

**What is installed in sandboxes:** edit `Dockerfile`, run `./build-rootfs.sh`, restart. Saves go on working: they hold only what
differs from the image, and the user's version of a file wins.

**What a call can do:** the handler is in `main.rs`, the message goes through `App::call`, `handle()` in `agent.py` answers it.
Add it to `python/sandboxd.py`, `tests/check.py` and [usage.md](usage.md) too.

### Update gVisor

Look up the [latest release](https://github.com/gvisor/gvisor/tags), then:

```sh
mv gvisor gvisor.old; mkdir gvisor; cd gvisor
# the four lines of "From nothing", with the new version in the address
cd ..; systemctl restart sandboxd; tests/check.py --full && tests/bench.py --note "gVisor 2027..." && rm -r gvisor.old
```

If something fails, put the old one back. Saves are plain tar files and work with either.

## Tests

They run against the live service, next to whatever else uses it. They need root, to read `.env`.

| | |
| --- | --- |
| `tests/check.py` | Does everything still work? 2 to 4 minutes. Run it after every change |
| `tests/check.py --full` | Also with 400,000 files, and restarts in the middle of saves. A minute more. **Restarts the service** |
| `tests/check_agents.py` | LangGraph, Deep Agents and the OpenAI Agents SDK with the client. 10 seconds, needs `uv` |
| `tests/check_hermes.py` | The plugin with the real Hermes. 4 minutes |
| `tests/bench.py` | Did it get slower? 3 minutes. Compares with the last run, the history is in `bench.jsonl`. `--docker`, `--net` and `--build` measure more |

- No API key is needed: scripts play the model.
- **A bug gets a check that fails, then the fix.** Almost every odd line in `check.py` is a bug that happened.
- A new workload is one line in `bench.py`. Don't change old ones, or their history means nothing.
- Differences below 30% are noise if the machine does other things. Run it again.
- For code that saves or ends sandboxes, passing tests aren't enough: races that lost files were found by reading and by random
  use for minutes, not by these checks. Have such changes reviewed.

## Speed

Medians from `bench.py` on 4 shared virtual processors (AMD EPYC-Rome), 31 December 2026. Docker has the same files and limits.

| ms | sandboxd | Docker |
| --- | ---: | ---: |
| Create + first command | 33 | 234 |
| Create + first command, none ready | 151 | 208 |
| A command | 12 | 52 |
| A line of Python | 20 | 67 |
| Start Node | 149 | 89 |
| Calculate in Python | 2860 | 2752 |
| Compile C++ | 1041 | 692 |
| `npm install express` | 5151 | 3298 |
| Search 5000 files | 213 | 92 |
| Commit 5000 files | 2679 | 811 |
| Read 5000 files | 852 | 185 |
| End and save, 5000 files | 173 | |
| Start from that save | 296 | |

**Next to hosted sandboxes,** as [AIMultiple](https://aimultiple.com/ai-agent-sandbox) measured them from November 27 to December 28,
2026. sandboxd on December 31. Medians in seconds:

| s | sandboxd | E2B | Daytona | Modal | Vercel |
| --- | ---: | ---: | ---: | ---: | ---: |
| Create + first command | 0.03 | 0.48 | 0.64 | 0.67 | 0.51 |
| The same, each of 10 at once | 0.59 | 0.53 | 0.77 | 1.13 | |
| Build job: install | 29 | 13.5 | 5.6 | 14.7 | 7.8 |
| Build job: build | 14 | 7.3 | 4.1 | 10.9 | 6.1 |
| Build job: tests, 3 times | 166 | 76.5 | 40.3 | 106.7 | 67.3 |

This is **not a fair race,** so don't advertise with it. For starts, sandboxd was measured on the server itself with a sandbox kept
ready, the others over the internet. For the build, all had 2 processors, the others 4 GB and sandboxd 1. More on it
in [the roadmap](roadmap.md#what-is-known-and-what-isnt).

An idle sandbox takes 18 MB. Starting programs and opening files are slow because gVisor handles each system call itself. That
is the price of not sharing the kernel.

## Why it is like this

Each of these was measured, or was a bug.

**Isolation**
- *gVisor, not Firecracker:* works on servers without KVM, which is most cheap ones.
- *No network in the sandbox at all*, only a Unix socket to a proxy that knows names. So there are no firewall rules to get wrong.
  The proxy resolves the name itself and refuses private addresses, or an allowed name could lead to this machine.
- *Four capabilities:* found by taking away one at a time until it broke.
- *No setuid files in `rootfs/`:* it lies unpacked on the server, where they would be real.
- *Saves are never unpacked on the server*, only by gVisor inside the new sandbox.

**Speed**
- *A helper in the sandbox instead of `runsc exec`:* that takes 11 ms before anything runs.
- *`pidfd` instead of `Popen.wait(timeout)`:* that polls, and added 8 ms to each command.
- *Python code runs in a fork of the helper:* 18 ms instead of 33, and 80 with a few imports.
- *Rust:* the same service in Blood was as small and as fast, but the language is not finished.

**Robustness**
- *Output goes to files, not pipes:* a background process would hold a pipe open, and the call would never end.
- *1 GB for each sandbox:* gVisor's own memory counts too, 80 MB and more, and it is slow to give back what programs no longer use.
  With 512 MB nothing was left for files. They were read again and again, and a build that takes half a minute took more than five in
  3 of 7 tries. Docker did it with 512 MB each time.
- *Two processors for each sandbox:* `npm ci` and builds take half as long as with one. The cap for all sandboxes stays where it was, so
  several busy ones share it. That slows the others down: next to two that use all they can, a short command takes 50 to 280
  ms instead of 17, and one in 20 takes 0.2 to 0.5 s.
- *`memory.high` 16 MB below the limit:* data not yet written to disk counts as memory. Without this 3 of 36 fast writers were
  killed, with it 0 of 84. With a wide gap, programs that really need too much crawl for minutes instead of ending.
- *`tini`:* without it `while kill -0 $PID` never ended, as finished jobs were not cleaned up.
- *Stopping kills the whole session, again until nothing is found:* `timeout` makes a process group of its own, and `pkill` misses
  what starts while it looks.
- *Calls run in a task of their own:* a client that hangs up would otherwise leave things half done.
- */tmp/.on-disk in the image:* gVisor puts an empty `/tmp` into memory.
- *A request counts for its user until its answer is read* (`limit`, `Taken`): downloads that nobody read took 16 MB each, and 150 of
  them would have ended the service. Also when the client hangs up, as the work goes on for up to 20 seconds.

**Saving**
- *`runsc tar`, not `fscheckpoint`:* that is faster, but its files can be damaged without anyone noticing, and only the same version
  of gVisor can read them.
- *Files only, no memory:* memory would hold passwords, and break with every update of gVisor.
- *A paused sandbox is not resumed after its last save:* commands finished in between, were reported as done, and lost.
- *Everything about a name happens under its lock* (`App::lock`): create, save, end, copy, delete.
- *A save stops when the sandbox's memory runs out:* gVisor needs 1.7 KB per file and as much again to save it.
- *A command that died with its sandbox is not repeated by the client:* it may have done half of its work.

## Left out on purpose

| | Add it when |
| --- | --- |
| Output while a command runs, a terminal | People watch, not only agents. Until then: a log file and `tail` |
| An address for servers in a sandbox | Somebody has to look at what an agent built |
| An MCP server | An agent that isn't written in Python needs it. The standard changed a lot in 2026 |
| Copies of saves in the cloud | `rclone` isn't enough any more |
| Several servers | One isn't enough |
| E2B's API | Tools made for E2B should run here |
