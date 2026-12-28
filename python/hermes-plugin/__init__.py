"""Hermes terminal backend: commands, file tools and execute_code run in a sandboxd sandbox."""
import hashlib
import os
import socket
import sys
import threading
import uuid
from contextlib import suppress
from pathlib import Path

from hermes_constants import get_hermes_home
from hermes_sdk import Plugin
from hermes_sdk.terminal import EnvironmentConnectionError, ScriptBackend, TerminalEnvironmentProvider
from terminal_backends.lifecycle import cleanup_vm

sys.path.append(str(Path(__file__).resolve().parents[1]))  # sandboxd.py, next to the folder the symlink leads to
from sandboxd import Result, Sandbox, SandboxError, SandboxGone

# How long a sandbox may sit unused. Has to be longer than Hermes keeps an unused environment, which is
# terminal.lifetime_seconds, 300 by default, or commands after a break fail once.
TTL_S = 600


class Job:
    """A ProcessHandle: one running script."""

    returncode = None
    _socket = None
    _killed = False

    def __init__(self, backend, request):
        read, write = os.pipe()
        self.stdout = open(read, encoding="utf-8", errors="replace")
        self._thread = threading.Thread(target=self._run, args=(backend, request, open(write, "wb")), daemon=True)
        self._thread.start()

    def _run(self, backend, request, out):
        box, name, code = backend.box, f"hermes-job-{uuid.uuid4().hex}", 1
        # The output takes a detour through a file: run() returns 1 MB at most, too little to patch a large
        # file, and nothing after kill(). The script is in one too, or `pkill -f` in it would hit its own shell.
        # That one is not on the disk, so that `rm` still works when the disk is full.
        files, output = f"/dev/shm/{name}", f"/tmp/.{name}"
        shell = "exec bash -l" if request.login else "."
        try:
            box.write(f"{files}/in", request.stdin or "")
            box.write(f"{files}/script", request.script)
            try:
                # The timeout is only a backstop, Hermes calls kill() at its own.
                r = box.run(f"exec <{files}/in >{output} 2>&1; {shell} {files}/script", timeout_s=3600,
                            on_connect=self._connected)
            except Exception:
                if not self._killed:
                    raise
                r = Result(137, "", "", False)
            try:
                text = box.read(output)
            except SandboxError as e:
                if e.status != 400:  # 400: larger than 16 MB, or killed before it existed
                    raise
                text = box.run(f"[ -e {output} ] && echo '[over 16 MB of output, this is only the end]' "
                               f"&& tail -c 1000000 {output}").stdout.encode()
            out.write(text + r.stderr.encode())  # stderr: sandboxd says when the disk is full
            code = 124 if r.exit_code is None else r.exit_code
        except SandboxGone as e:
            files = "file changes since the last save, normally every 30 seconds" if backend.name else "all files"
            out.write(f"\n[The sandbox is gone: {e}. Lost are its background processes and {files}. "
                      "The next command gets a new one.]\n".encode())
            backend.give_up()
        except Exception as e:
            out.write(f"\n[sandboxd failed, it is unknown whether the command ran: {e}]\n".encode())
        out.close()
        self.returncode = code
        with suppress(Exception):
            box.run(f"rm -rf {files} {output}")

    def _connected(self, sock):
        self._socket = sock
        if self._killed:  # kill() came first and had no socket to shut down
            self.kill()

    def kill(self):
        self._killed = True
        if self._socket:
            with suppress(OSError):  # it has just ended
                self._socket.shutdown(socket.SHUT_RDWR)

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self._thread.join(timeout)
        return self.returncode


class Backend(ScriptBackend):
    closed = lost = False

    def __init__(self, box, name, task_id):
        self.box, self.name, self.task_id = box, name, task_id

    def start(self, request):
        return Job(self, request)

    def give_up(self):
        self.lost = True
        if not self.closed:  # or this would remove its successor
            cleanup_vm(self.task_id)  # calls close(). Without this Hermes would keep using the dead sandbox

    def close(self):
        self.closed = True
        # One with a name is left running, as Hermes' Docker backend does it: another Hermes process may be
        # using it. It is saved and ends TTL_S after its last use.
        if not self.name:
            self.box.delete()


def announce(env, news):
    """Tells the agent once."""
    execute = env.execute

    def first(*args, **kwargs):
        result = execute(*args, **kwargs)
        if kwargs.get("bounded_capture"):  # that is the terminal tool, others would trip over the text
            result["output"] = f"[{news}]\n{result['output']}"
            env.execute = execute
        return result

    env.execute = first


class Provider(TerminalEnvironmentProvider):
    name = "sandboxd"
    default_cwd = "/home/user"
    strip_env_keys = frozenset({"SANDBOXD_TOKEN"})
    skip_container_guards = True  # nothing of the host is in there, a command can only break its own sandbox

    def __init__(self):
        self._backends = {}  # the last one of each task

    def is_available(self):
        return bool(os.getenv("SANDBOXD_TOKEN"))

    def create_environment(self, *, cwd, timeout, task_id="default", container_config=None, **_):
        name = None
        # At the start of a session Hermes looks what system this is, in an environment of its own.
        if (container_config or {}).get("container_persistent", True) and task_id != "prompt-backend-probe":
            home = os.path.realpath(get_hermes_home())
            name = "hermes-" + hashlib.sha256(f"{home}\n{task_id}".encode()).hexdigest()[:32]
        try:
            box = Sandbox(os.getenv("SANDBOXD_ALLOW", ""), TTL_S, name=name)
            if box.files == "saved":
                box.run("rm -f /tmp/.hermes-job-*")  # output of commands that ran when it died, perhaps gigabytes
        except (SandboxError, OSError) as e:
            if getattr(e, "status", 0) == 409:
                raise EnvironmentConnectionError(
                    "SANDBOXD_ALLOW was changed, but this sandbox still runs with the old value. It ends "
                    f"{TTL_S // 60} minutes after its last use and keeps its files, then the new value counts",
                    retry_hint="Tell the user. To go on at once, set SANDBOXD_ALLOW back.") from e
            raise EnvironmentConnectionError(f"sandboxd gave no sandbox: {e}") from e
        backend, earlier = Backend(box, name, task_id), self._backends.get(task_id)
        env = backend.open(cwd=cwd, timeout=timeout, scratch="/tmp")
        if box.files == "saved" or box.files == "running" and earlier and earlier.lost:
            announce(env, "This ran in a new sandbox with the files of the earlier one as they were last saved. "
                          "Its background processes are gone.")
        elif box.files == "new" and earlier:
            announce(env, "This ran in a new, empty sandbox. The earlier one is gone, with all its files and "
                          "background processes.")
        self._backends[task_id] = backend
        return env


plugin = Plugin()
plugin.provider(Provider())
