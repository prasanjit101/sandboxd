"""Client for sandboxd. One file, standard library only.

    from sandboxd import Sandbox

    with Sandbox(allow="packages") as box:
        print(box.run("pip install -q six && python3 -c 'import six; print(six.__version__)'").stdout)

Needs SANDBOXD_TOKEN in the environment. Safe to use from several threads.
"""
import atexit
import http.client
import json
import os
import sys
import threading
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit


class SandboxError(Exception):
    def __init__(self, status, message):
        super().__init__(f"{message} (HTTP {status})")
        self.status = status


class SandboxGone(SandboxError):
    """It expired or was deleted (status 404), or died during the call, probably out of memory (410).

    Without a name its files are lost, with one they are as last saved.
    """


@dataclass
class Result:
    exit_code: int | None  # None: stopped by the timeout
    stdout: str
    stderr: str
    truncated: bool


class Sandbox:
    def __init__(self, allow="", ttl_s=900, id=None, name=None, copy_of=None):
        """Creates a sandbox, or takes over the running one with this `id`.

        allow: domains it may reach, comma-separated, such as "packages,api.example.com".
        ttl_s: seconds it may sit unused before it is ended.
        name: keeps its files. The next sandbox with this name goes on with them, or is the same one
            if it still runs. Programs don't go on.
        copy_of: starts with a copy of the files of this name.

        `files` tells what it started with: "new", "saved", or "running" if it was running already.
        """
        self._url = urlsplit(os.environ.get("SANDBOXD_URL", "http://127.0.0.1:8030"))
        self._token = os.environ["SANDBOXD_TOKEN"]
        self._name = name
        self.id, self.files = id, "running"
        if not id:
            query = {"allow": allow, "ttl_s": ttl_s, "name": name, "copy_of": copy_of}
            made = json.loads(self._send("POST", "/sandboxes", {k: v for k, v in query.items() if v is not None}, timeout=330))
            self.id, self.files = made["id"], made["files"]

    def _send(self, method, path, query=None, body=None, timeout=30, on_connect=None):
        connect = http.client.HTTPSConnection if self._url.scheme == "https" else http.client.HTTPConnection
        c = connect(self._url.netloc, timeout=timeout)
        try:
            c.connect()
            if on_connect:
                on_connect(c.sock)
            headers = {"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"}
            c.request(method, f"{path}?{urlencode(query)}" if query else path, body, headers)
            r = c.getresponse()
            data = r.read()
        finally:
            c.close()
        if r.status >= 400:
            raise (SandboxGone if r.status in (404, 410) else SandboxError)(r.status, data.decode(errors="replace"))
        return data

    def _exec(self, timeout_s, on_connect=None, **req):
        data = self._send("POST", f"/sandboxes/{self.id}/exec", None, json.dumps({**req, "timeout_s": timeout_s}),
                          timeout_s + 15, on_connect)
        return Result(**json.loads(data))

    def run(self, cmd, cwd="", env=None, timeout_s=60, on_connect=None):
        """Runs a bash command. `on_connect` gets the socket, shutting that down stops the command."""
        return self._exec(timeout_s, on_connect, cmd=cmd, cwd=cwd, env=env or {})

    def python(self, code, cwd="", env=None, timeout_s=60):
        """Runs Python code in a new process, faster than `run("python3 ...")`."""
        return self._exec(timeout_s, python=code, cwd=cwd, env=env or {})

    def read(self, path):
        return self._send("GET", f"/sandboxes/{self.id}/files", {"path": path})

    def write(self, path, data):
        self._send("PUT", f"/sandboxes/{self.id}/files", {"path": path}, data.encode() if isinstance(data, str) else data)

    def delete(self, save=True):
        """Ends it. If it has a name, its files are saved first, unless `save` is False.

        Raises SandboxError if that fails, then it goes on, and SandboxGone if it had died unsaved.
        """
        try:
            self._send("DELETE", f"/sandboxes/{self.id}", None if save else {"save": "no"}, timeout=330)
        except SandboxGone as e:
            if e.status == 410 and self._name and save:
                raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.delete()


def saved():
    """Lists what is saved: name, bytes and time of each."""
    return json.loads(Sandbox(id="-")._send("GET", "/saved"))


def forget(name):
    """Deletes what is saved under this name, and ends its sandbox if it runs."""
    try:
        Sandbox(id="-")._send("DELETE", f"/saved/{name}")
    except SandboxGone:
        pass


def usage(month=""):
    """What was used in a month like "2026-12", by user and day. Only the key from .env sees all users."""
    return json.loads(Sandbox(id="-")._send("GET", "/usage", {"month": month} if month else None))


def tools(allow="", ttl_s=3600, name=None):
    """Two functions to give an agent, for LangGraph and anything else that takes Python functions.

    They share one sandbox, so call this once per conversation, not once per server. It is created
    on first use, again if it was lost, and deleted when this process ends. With a `name`, such as
    the id of the conversation, its files are kept and are there again next time.
    """
    box, lock = None, threading.Lock()  # agents call tools in parallel

    def call(method, *args, **kwargs):
        nonlocal box
        note, files = "", "its files are as last saved" if name else "all its files are gone"
        while True:
            with lock:
                if box is None:
                    box = Sandbox(allow, ttl_s, name=name)
                    if box.files != "running":  # or it belongs to another process
                        atexit.register(box.delete)
                mine = box
            try:
                r = getattr(mine, method)(*args, **kwargs)
                break
            except SandboxGone as e:
                with lock:
                    if box is mine:
                        box = None
                if e.status == 410:  # not run again, it may have done half of its work
                    return f"[the sandbox died while this ran, probably out of memory (512 MB). The next call gets a new one, {files}]"
                note = f"[the sandbox had ended, this ran in a new one, {files}]\n"
        out = r.stdout + r.stderr
        if len(out) > 30_000:
            out = f"{out[:10_000]}\n[... {len(out) - 30_000} characters left out ...]\n{out[-20_000:]}"
        end = "[stopped: timeout]" if r.exit_code is None else f"[exit code {r.exit_code}]"
        return f"{note}{out}\n{end}"

    def bash(command: str, timeout_s: int = 120) -> str:
        """Run a bash command in your private Linux sandbox and get its output.

        Files in /home/user stay between calls, `cd` and variables do not. Python, Node, git, uv,
        ripgrep and gcc are installed. Start servers with `cmd >log 2>&1 &`.

        Args:
            command: The bash command or script to run.
            timeout_s: Seconds after which it is stopped, at most 3600.
        """
        return call("run", "exec 2>&1\n" + command, timeout_s=timeout_s)

    def python(code: str, timeout_s: int = 120) -> str:
        """Run Python code in your private Linux sandbox and get what it prints.

        Each call is a new process, so save what you need to files in /home/user.

        Args:
            code: The Python code to run.
            timeout_s: Seconds after which it is stopped, at most 3600.
        """
        return call("python", code, timeout_s=timeout_s)

    return [bash, python]


if __name__ == "__main__":  # python3 sandboxd.py [month]: who used how much
    print(f"{'user':20}{'sandboxes':>10}{'hours':>10}{'CPU hours':>10}{'sent GB':>10}{'got GB':>10}{'saved GB*h':>12}")
    for user, days in usage(*sys.argv[1:2]).items():
        total = {k: sum(d[k] for d in days.values()) for k in next(iter(days.values()))}
        print(f"{user:20}{total['sandboxes']:10}{total['sandbox_seconds'] / 3600:10.2f}{total['cpu_seconds'] / 3600:10.2f}"
              f"{total['sent_bytes'] / 1e9:10.3f}{total['received_bytes'] / 1e9:10.3f}{total['saved_gb_hours']:12.3f}")
