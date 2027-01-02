# Using sandboxd

- [Start](#start)
- [Agents](#agents)
- [Keep files and copy them](#keep-files-and-copy-them)
- [Internet](#internet)
- [Long jobs and servers](#long-jobs-and-servers)
- [Limits](#limits)
- [Python client](#python-client)
- [HTTP API](#http-api)
- [Errors](#errors)

## Start

You need the address of the server and a key. On the server itself the key is in `/opt/services/sandboxd/.env`;
elsewhere ask whoever runs it.

```sh
pip install /opt/services/sandboxd/python       # or copy python/sandboxd.py, it is one file without dependencies
export SANDBOXD_TOKEN=...
export SANDBOXD_URL=https://sandboxes.example.com   # not needed on the server itself
```

```python
from sandboxd import Sandbox

with Sandbox() as box:
    r = box.run("echo hello; ls /nope")
    print(r.exit_code, r.stdout, r.stderr)

    box.write("data.csv", "a,b\n1,2\n")
    print(box.python("print(open('data.csv').read())").stdout)
```

Each call is a new shell in `/home/user`. Files stay, variables and `cd` don't: use `cwd=` and `env=`.
Calls from several threads run in parallel.

## Agents

Make one `tools()` or `Sandbox` **per conversation**, or conversations share files.

**LangGraph**, and anything else that takes Python functions as tools:

```python
from langchain.agents import create_agent
from sandboxd import tools

agent = create_agent(model, tools=tools(allow="packages", name=conversation_id))
```

This gives the agent two tools, `bash` and `python`. The sandbox is made when the first is used. If it is lost
the agent is told, and goes on in a new one.

**OpenAI Agents SDK**

```python
from agents import Agent, function_tool

agent = Agent(name="coder", tools=[function_tool(f) for f in tools(allow="packages")])
```

**Deep Agents**: its own shell and file tools then work in the sandbox.

```python
from deepagents import create_deep_agent
from sandboxd import Sandbox
from sandboxd_deepagents import sandboxd_backend

with Sandbox(allow="packages") as box:
    agent = create_deep_agent(model=model, backend=sandboxd_backend(box))
    agent.invoke(...)
```

**Hermes Agent**: a plugin, see [python/hermes-plugin](../python/hermes-plugin/README.md).

**Other languages**: the [HTTP API](#http-api) is five requests.

## Keep files and copy them

```python
box = Sandbox(name="chat-42")         # goes on with the files of the last sandbox of that name
trial = Sandbox(copy_of="chat-42")    # starts with a copy, which can go its own way
```

`box.files` says what you got: `new`, `saved`, or `running` if it is the one that still ran.
A name has 1 to 64 letters, digits, `-` or `_`.

- **When:** files are saved when the sandbox ends or expires, when sandboxd stops, and every 30 seconds while it is used.
  If it dies, for example out of memory, it goes back to the last of these. What a background job does after the last
  call is only saved when the sandbox ends or expires.
- **What:** all files that differ from the image, wherever they are. Running programs are not saved.
- **How long:** a sandbox stands still while it is saved: 10 ms for a few files, a second or two for a large project,
  10 seconds for a full disk. Large ones are saved less often. More than about 200,000 files can't be saved.
- **If it fails:** the sandbox goes on, and the call that wanted to end it fails with 507. The last good save stays.
  `box.delete(save=False)` ends it without saving.
- **Together:** several programs can use one name at once, with the same `allow`. It ends for all when one ends it.
- **Until when:** until you delete it with `forget(name)`. With more than 5 GB of saves you can't use names until you have
  deleted some; `copy_of` still works, to look at what is in them.

```python
from sandboxd import saved, forget

for s in saved():
    print(s["name"], s["bytes"], s["time"])
forget("chat-42")
```

## Internet

There is none unless you ask. `allow` is a comma-separated list, fixed for the life of the sandbox:

| `allow` | Reaches |
| --- | --- |
| `packages` | PyPI, npm, Yarn, crates.io, nodejs.org and GitHub, see [packages.txt](../packages.txt) |
| `api.example.com` | That host |
| `*.example.com` | All hosts below it, not itself |
| `*` | Everything public |

Your key may allow only `packages`, or nothing.

Only HTTPS on port 443 works, for programs that respect `HTTPS_PROXY`. Most do: pip, uv, npm, pnpm, git, curl, cargo,
Python requests, Node's fetch. SSH doesn't, but git uses HTTPS for GitHub's SSH addresses.

**This limits what an agent reaches, it doesn't stop leaks.** Anyone can receive data through GitHub or npm with their
own key, and on shared CDNs an allowed name can lead to other sites. So don't put secrets or private data in a sandbox
that has internet access and reads untrusted pages or code.

## Long jobs and servers

A call lasts at most an hour. Start longer jobs in the background, and look in on them:

```sh
setsid bash -c 'npm test; echo $? >job.exit' >job.log 2>&1 & echo $!   # prints the PID
tail -c 4000 job.log; cat job.exit                                     # job.exit appears at the end
kill -- -PID                                                           # stops it and its children
```

Redirect the output, or it is lost. A job doesn't keep an unused sandbox from expiring, only calls do. A server started
like this is reachable from other calls to the same sandbox (`curl localhost:3000`), not from outside.

## Limits

| | |
| --- | --- |
| CPU, memory, disk | 2 CPUs, or less while others are busy, 1 GB, 2 GB. Programs can use some 700 MB, the rest is for gVisor and for files in use. Out of memory, the sandbox dies; with a full disk it goes on |
| Lifetime | Ends 15 minutes after the last call. `ttl_s` changes that, up to a day |
| One call | 60 seconds. `timeout_s` changes that, up to an hour |
| Output | The last 1 MB of each of stdout and stderr, then `truncated` is true |
| One file through the API | 16 MB. Larger ones: let the sandbox download them, or send parts |
| One command | 1 MB. Send larger input as a file |
| Requests | 200 per second. At once 16 for each sandbox your key allows, and 16 more. 64 MB of large files at once: more waits up to 10 seconds. An answer counts until you have read it |
| Installed | Python 3.13 with pip, uv and pytest, Node 26 with npm, pnpm and yarn, git, gcc, g++, make, curl, ripgrep, jq, tmux |
| Processor time a month | What your key allows. When it is used up your sandboxes are saved and ended. `usage()` shows it |
| User | `user`, not root: `pip install` and `npm install -g` work, `apt install` doesn't |
| Speed | Starting programs and reading many small files is slower than on a normal machine, see [the numbers](development.md#speed) |

## Python client

| | |
| --- | --- |
| `Sandbox(allow="", ttl_s=900, id=None, name=None, copy_of=None)` | Creates one, or takes over the running one with that `id` |
| `.run(cmd, cwd="", env=None, timeout_s=60)` | Runs a bash command. Returns `exit_code`, `stdout`, `stderr`, `truncated` |
| `.python(code, cwd="", env=None, timeout_s=60)` | Runs Python code in a new process, faster than `run("python3 ...")` |
| `.read(path)`, `.write(path, data)` | Bytes of a file. Relative paths start at `/home/user`, folders are made |
| `.delete(save=True)` | Ends it, after saving if it has a name. `with` does this by itself |
| `.id`, `.files` | Its id, and `new`, `saved` or `running` |
| `tools(allow="", ttl_s=3600, name=None)` | `bash` and `python` as functions for an agent |
| `saved()`, `forget(name)` | Lists saves, deletes one |
| `usage(month="")` | What you used, by user and day |

An `exit_code` of `None` means the timeout stopped it. All calls block; in async code use `asyncio.to_thread`.

## HTTP API

Every request needs `Authorization: Bearer <key>`.

| Request | |
| --- | --- |
| `POST /sandboxes?ttl_s=900&allow=packages&name=...&copy_of=...` | Creates one, all parameters are optional. Answers `{"id": "...", "files": "new"}` |
| `POST /sandboxes/{id}/exec` | JSON body: `cmd` (bash) or `python` (code), and optionally `cwd`, `env` (an object) and `timeout_s`. Answers `{"exit_code", "stdout", "stderr", "truncated"}`; `exit_code` is null after a timeout |
| `PUT /sandboxes/{id}/files?path=...` | Writes the body to a file |
| `GET /sandboxes/{id}/files?path=...` | The file's bytes |
| `DELETE /sandboxes/{id}` | Ends it at once, even while a command runs. Saves it first if it has a name, except with `?save=no` |
| `GET /sandboxes` | Your running ones |
| `GET /saved`, `DELETE /saved/{name}` | Your saves. Deleting one also ends its sandbox if it runs |
| `GET /usage?month=2026-12` | What you used |

Closing the connection stops the command. Nothing else needs to be done to interrupt one.

```sh
A="Authorization: Bearer $SANDBOXD_TOKEN"; U=${SANDBOXD_URL:-http://127.0.0.1:8030}/sandboxes
id=$(curl -s -X POST -H "$A" $U | grep -oE '[0-9a-f]{32}')
curl -s -H "$A" --json '{"cmd": "echo hello > a.txt; ls -l"}' $U/$id/exec
curl -s -H "$A" --json '{"python": "print(open(\"a.txt\").read())"}' $U/$id/exec
curl -s -H "$A" -T /etc/hostname "$U/$id/files?path=b.txt"
curl -s -H "$A" "$U/$id/files?path=b.txt"
curl -s -H "$A" -X DELETE $U/$id
```

## Errors

The body says what is wrong. In Python they raise `SandboxError` with a `status`, 404 and 410 its subclass `SandboxGone`.

| | |
| --- | --- |
| 400 | The request or the file operation failed, for example no such file |
| 401 | Wrong or missing key |
| 403 | Your key doesn't allow this internet access |
| 404 | No such sandbox: it ended or expired. Nothing was run |
| 409 | The name is taken, or runs with another `allow` |
| 410 | The sandbox died, probably out of memory. The command may have done half of its work |
| 413 | A file of more than 16 MB, or a command of more than 1 MB |
| 429 | You have as many sandboxes as your key allows, have used your hours of processor time this month, or sent [too many requests](#limits). The body says which |
| 503 | All sandboxes of the server are in use, or it is restarting. Try again |
| 507 | The files can't be saved: too many, too large, or you have more than 5 GB of saves |
