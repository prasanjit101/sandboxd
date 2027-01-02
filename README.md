# sandboxd

Runs AI agents' commands in throwaway Linux sandboxes on your own server, isolated by [gVisor](https://gvisor.dev).
Small and fast: a sandbox is there in 30 ms, a command takes 15 ms, an idle sandbox takes 18 MB.

```python
from sandboxd import Sandbox, tools

with Sandbox(name="chat-42", allow="packages") as box:       # its files are kept for the next time
    print(box.run("pip install -q six && python3 -c 'import six; print(six.__version__)'").stdout)

agent = create_agent(model, tools=tools(name="chat-42"))     # LangGraph: gives an agent bash and python
```

- **[Use it](docs/usage.md)**: from Python, LangGraph, Deep Agents, the OpenAI Agents SDK, Hermes or over HTTP.
  Keeping and copying files, internet access, limits, errors.
- **[Set it up and run it](docs/setup.md)**: a new server in one command, keys for other people, who used how much,
  backups, problems.
- **[Have it reviewed](docs/security-review.md)**: a brief for a security reviewer, with what we know is weak.
- **[What to build next](docs/roadmap.md)**: a proposal, in order, with what isn't known yet.
- **[Develop it](docs/development.md)**: how it works, building, tests and benchmarks, and why things are the way they are.

## What you get

- Each sandbox has up to 2 CPUs, 1 GB of memory and 2 GB of disk, with Python, Node, git, a C compiler and more.
- No internet access unless you ask for it, and then only to the domains you name.
- Files of named sandboxes are saved by themselves and can be copied. Running programs are not saved.
- Several users with a key each, who don't see each other.

## What to know first

**Fine for your own agents. Before you let strangers in,** put it on a server of its own and have its security reviewed:
nobody has tried to break out of it yet. [More on that](docs/setup.md#before-you-let-strangers-in).
Found a problem? [Report it privately](SECURITY.md).

## License

[Apache-2.0](LICENSE)
