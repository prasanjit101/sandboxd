# sandboxd

gVisor sandboxes for AI agents. [How it works, building and tests](docs/development.md), [the API](docs/usage.md).

- **After any change to `src/`, `agent.py` or `packages.txt`:** `cargo build --release && systemctl restart sandboxd && tests/check.py`.
  It takes minutes, so run it in the background.
- **A restart interrupts everyone who uses the service**, and ends sandboxes without a name. Look first whether somebody does:
  when nobody does, `ls /run/sandboxd` shows `runsc` and two ids, of the sandboxes kept ready.
- **Never commit, print or copy `.env` or `users`.** They hold the keys.
- **Never unpack files from `/var/lib/sandboxd/saved` on this machine.** Untrusted code wrote them.
- **A bug gets a check in `tests/check.py` that fails, then the fix.** Read "Why it is like this" in docs/development.md before you
  simplify something odd.
- **[docs/roadmap.md](docs/roadmap.md) is a proposal.** Don't build from it unless asked.
- **This repository is public on GitHub:** no private names, addresses or clients' data in files or commits.
