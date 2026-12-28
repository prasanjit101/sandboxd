#!/usr/bin/env python3
"""Checks python/hermes-plugin with the real Hermes, through its own plugin loader and tool functions.

Takes 3 to 4 minutes and up to 3 sandboxes. Needs Python 3.14, GitHub and PyPI, and 450 MB in $TMPDIR, which
is RAM if /tmp is a tmpfs. No API key: the agent talks to a scripted server in here. Cleans up after itself.
"""
import json
import os
import random
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERMES = "v1.1.2"
ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.append(str(ROOT / "python"))
import sandboxd


def main():
    """Installs Hermes in a temporary directory and runs this file again in there."""
    signal.signal(signal.SIGTERM, lambda *_: sys.exit("stopped"))  # or the clean-up below is skipped
    os.environ.update(line.split("=", 1) for line in (ROOT / ".env").read_text().split())
    with tempfile.TemporaryDirectory(prefix="check-hermes-", ignore_cleanup_errors=True) as tmp:
        start, src, made = time.time(), f"{tmp}/hermes", Path(tmp, "sandboxes")
        Path(src).mkdir()
        skip = " ".join(f"--exclude='*/{d}'" for d in ("apps", "tests", "website", "assets", "optional-skills"))
        url = f"https://github.com/NousResearch/hermes-agent/archive/refs/tags/{HERMES}.tar.gz"
        subprocess.run(f"curl -sSfL {url} | tar xz -C {src} --strip-components=1 {skip}", shell=True, check=True)
        env = {"PATH": os.environ["PATH"], "HOME": tmp, "TMPDIR": tmp, "HERMES_HOME": f"{tmp}/home", "PIP_NO_CACHE_DIR": "1",
               "PYTHONDONTWRITEBYTECODE": "1", "SANDBOXD_TOKEN": os.environ["SANDBOXD_TOKEN"], "SANDBOXES": str(made)}
        subprocess.run([sys.executable, "-m", "venv", f"{tmp}/venv"], check=True)
        subprocess.run([f"{tmp}/venv/bin/pip", "install", "-q", "--disable-pip-version-check", "-e", src], env=env, check=True)
        for home in Path(tmp, "home"), Path(tmp, "home2"):
            (home / "plugins").mkdir(parents=True)
            (home / "plugins/sandboxd").symlink_to(ROOT / "python/hermes-plugin")
            (home / "config.yaml").write_text("terminal: {backend: sandboxd}\nplugins: {enabled: [sandboxd]}\n")
        print(f"Hermes {HERMES} installed ({time.time() - start:.0f} s)", flush=True)
        try:
            return subprocess.run([f"{tmp}/venv/bin/python", __file__, "inside"], env=env).returncode
        finally:
            remove(made)


def remove(made):
    """Deletes the sandboxes and saves listed in this file."""
    for line in set(made.read_text().splitlines()) if made.exists() else ():
        id, name = line.split(" ")
        sandboxd.forget(name) if name else sandboxd.Sandbox(id=id).delete()


def load_plugin():
    create = sandboxd.Sandbox.__init__

    def recorded(self, *args, **kwargs):
        create(self, *args, **kwargs)
        with open(os.environ["SANDBOXES"], "a") as f:
            f.write(f"{self.id} {kwargs.get('name') or ''}\n")
    sandboxd.Sandbox.__init__ = recorded

    from hermes_cli.plugins import discover_plugins
    discover_plugins()


def second(command):
    """Another Hermes process, that runs one command and ends."""
    load_plugin()
    from tools.terminal_tool import terminal_tool
    print(terminal_tool(command))


def inside():
    load_plugin()
    from hermes_sdk.terminal import ShellScript
    from run_agent import AIAgent
    from terminal_backends.lifecycle import _cleanup_inactive_envs, cleanup_all_environments, cleanup_vm
    from terminal_backends.process_registry import process_registry as processes
    from tools.builtin.files.tool import patch_tool, read_file_tool, write_file_tool
    from tools.code_execution_tool import execute_code
    from tools.context import set_interrupt
    from tools.terminal_tool import _active_environments, terminal_tool

    failed = []

    def check(f):
        start = time.time()
        try:
            note = f() or ""
        except Exception as e:
            failed.append(f.__name__)
            note = f"FAILED: {type(e).__name__}: {str(e)[:1000]}"
        print(f"{f.__name__:30} {time.time() - start:5.1f} s  {note}".rstrip(), flush=True)

    def sh(command, **kwargs):
        return json.loads(terminal_tool(command, **kwargs))

    def background(command):
        return sh(command, background=True)["session_id"]

    def backend():
        return _active_environments["default"]._backend

    def running():
        return {s["id"] for s in json.loads(sandboxd.Sandbox(id="-")._send("GET", "/sandboxes"))}

    def median(f):
        times = []
        for i in range(15):
            start = time.perf_counter()
            f(i)
            times.append(time.perf_counter() - start)
        return f"{statistics.median(times) * 1000:.0f} ms"

    @check
    def basics():
        r = sh("id -un; mkdir -p 'a b'; cd 'a b'; export X='1 2'; env | grep -ci sandboxd_; echo err >&2; (exit 3)")
        assert r["output"].split() == ["user", "0", "err"] and r["exit_code"] == 3, r
        r = sh('pwd; echo "$X"; cd')
        assert r["output"] == "/home/user/a b\n1 2", r
        tools = ["terminal", "execute_code"]
        r = execute_code("from hermes_tools import terminal\nx = 41\nprint(terminal('id -un')['output'])", enabled_tools=tools)
        assert json.loads(r)["output"].strip() == "user", r
        r = execute_code("print(x + 1)", enabled_tools=tools)
        assert json.loads(r)["output"].strip() == "42", r

    @check
    def speed():
        return (f"terminal {median(lambda i: terminal_tool('true'))}, "
                f"write_file {median(lambda i: write_file_tool(f'/home/user/{i}', 'x'))}, "
                f"read_file {median(lambda i: read_file_tool(f'/home/user/{i}'))}")

    @check
    def poll_during_long_command():  # Hermes takes a process for dead when its polls are answered late
        server = background("python3 -m http.server 8000")
        job = background("for i in 1 2 3 4 5 6; do echo tick $i; sleep 5; done; exit 7")
        r = sh("sleep 25; curl -sI localhost:8000", timeout=60)
        assert "200 OK" in r["output"] and processes.poll(server)["status"] == "running", (r, processes.poll(server))
        r = processes.wait(job, timeout=30)
        assert r["exit_code"] == 7 and "tick 6" in str(r), r
        processes.kill_process(server)
        assert sh("sleep 1; pgrep -f http.server")["exit_code"] == 1, "the server survived kill_process"

    @check
    def four_parallel_callers():
        busy, times, wrong = background("while :; do :; done"), [], []

        def caller(k):
            for i in range(15):
                start = time.time()
                r = sh(f"echo {k}-{i}; (exit {i})")
                times.append(time.time() - start)
                if (r["output"], r["exit_code"]) != (f"{k}-{i}", i):
                    wrong.append(r)
        threads = [threading.Thread(target=caller, args=(k,)) for k in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert not wrong and processes.poll(busy)["status"] == "running", (wrong[:2], processes.poll(busy))
        processes.kill_process(busy)
        return f"next to a busy loop: median {statistics.median(times):.2f} s, slowest {max(times):.2f} s"

    @check
    def timeout():
        start = time.time()
        r = sh("echo begin; sleep 95", timeout=3)
        took = time.time() - start
        assert r["exit_code"] == 124 and "begin" in r["output"] and took < 5, (took, r)
        assert sh("pgrep -x sleep")["exit_code"] == 1, "the command still runs"
        return f"a limit of 3 s took {took:.1f} s"

    @check
    def interrupt():
        r = {}
        t = threading.Thread(target=lambda: r.update(sh("echo begin; sleep 95", timeout=100)))
        t.start()
        time.sleep(2)
        start = time.time()
        set_interrupt(True, t.ident)
        t.join()
        took = time.time() - start
        set_interrupt(False, t.ident)
        assert r["exit_code"] == 130 and "begin" in r["output"] and took < 2, (took, r)
        assert sh("pgrep -x sleep")["exit_code"] == 1, "the command still runs"
        return f"took {took:.1f} s"

    @check
    def kill_at_any_moment():  # also before there is a connection to close
        for _ in range(50):
            job = backend().start(ShellScript("sleep 95", False, 60, None))
            time.sleep(random.choice((0, 0.0005, 0.002, 0.005, 0.02)))
            job.kill()
            assert job.wait(5) == 137, job.poll()
        assert sh("sleep .5; pgrep -x sleep")["exit_code"] == 1, "a command still runs"

    @check
    def large_command_and_output():
        r = sh("cat <<'E' | wc -c\n" + "z" * 300_000 + "\nE")
        assert r["output"] == "300001", str(r)[:300]
        sh("python3 -c \"print('é😀' * 2_000_000)\" > big")
        r = _active_environments["default"].execute("cat big")["output"]
        assert r.strip() == "é😀" * 2_000_000, f"12 MB came back as {len(r)} characters"
        r = _active_environments["default"].execute("cat big big; echo END")["output"]
        assert "only the end" in r and r.endswith("END\n"), (r[:100], r[-100:])

    @check
    def patch_3_mb_file():
        sh("(for i in $(seq 30000); do printf '%0100d\\n' $i; done; echo LAST) > large")
        read_file_tool("/home/user/large", offset=30000)
        r = patch_tool(mode="replace", path="/home/user/large", old_string="LAST", new_string="DONE")
        assert sh("wc -c < large; tail -n1 large")["output"] == "3030005\nDONE", r[:300]

    @check
    def pkill_f_spares_its_own_shell():
        background("sleep 555")
        assert sh("pkill -f 'sleep 555'; echo ok")["output"] == "ok"

    @check
    def full_disk():
        r = sh("head -c 3G /dev/zero > fill", timeout=120)["output"] + sh("echo hi")["output"]
        sh("rm fill")
        assert "disk is full" in r and sh("echo ok")["output"] == "ok", r

    def crash():
        with suppress(sandboxd.SandboxGone):
            backend().box.run("kill -9 2")  # the helper in there that sandboxd talks to

    def timed(command):
        start = time.time()
        r = sh(command)
        return r["output"], f"{time.time() - start:.1f} s"

    from_save = "a new sandbox with the files of the earlier one as they were last saved"

    @check
    def lost_sandbox():
        sh("mkdir -p sub; cd sub; echo 1 > kept; export X=1")
        backend().box.delete()  # as sandboxd does after TTL_S
        r = sh("cat kept")
        assert r["exit_code"] == 1 and "sandbox is gone" in r["output"] and "since the last save" in r["output"], r
        out, took = timed("cat kept; echo x$X")
        assert from_save in out and out.endswith("1\nx"), out
        assert sh("cat kept")["output"] == "1", "told twice"

        process = background("sleep 95")
        crash()  # now Hermes' poll finds out first
        time.sleep(5)
        out = sh("cat kept")["output"]
        assert processes.poll(process)["status"] != "running" and from_save in out and out.endswith("1"), out

        crash()  # now a file tool
        read_file_tool("/home/user/sub/kept")
        r = json.loads(write_file_tool("/home/user/x", "x"))
        out = sh("cat kept")["output"]
        assert not r.get("error") and from_save in out and out.endswith("1"), (r, out)
        return f"first command from a save: {took}"

    @check
    def reaped_environment():
        sh("cd; echo 1 > note")
        time.sleep(1.1)
        _cleanup_inactive_envs(lifetime_seconds=1)
        assert not _active_environments
        out, took = timed("cat note")
        assert out == "1", out  # it still runs, so there is nothing to tell
        return f"first command in one that still runs: {took}"

    @check
    def second_process():
        def other(command, home="home"):
            env = {**os.environ, "HERMES_HOME": f"{os.environ['TMPDIR']}/{home}"}
            r = subprocess.run([sys.executable, __file__, "second", command], env=env, capture_output=True, text=True)
            assert r.returncode == 0, r.stderr[-1000:]
            return json.loads(r.stdout.splitlines()[-1])["output"]
        r = {}
        t = threading.Thread(target=lambda: r.update(sh("until [ -e stop ]; do sleep .2; done; echo alive")))
        t.start()
        assert other("cat note") == "1"
        sh("touch stop")
        t.join()
        assert r["output"] == "alive", f"the end of the other process disturbed us: {r}"
        assert "No such file" in other("cat note", "home2"), "two homes share a sandbox"
        backend().box.delete()
        out = other("cat note")
        assert from_save in out and out.endswith("1"), out
        assert "sandbox is gone" in sh("cat note")["output"]
        out = sh("cat note")["output"]  # the one the other process started
        assert from_save in out and out.endswith("1"), out

    @check
    def changed_allow():
        cleanup_vm("default")
        os.environ["SANDBOXD_ALLOW"] = "packages"
        r = sh("cat note")
        del os.environ["SANDBOXD_ALLOW"]
        assert r["status"] == "degraded" and "SANDBOXD_ALLOW was changed" in r["reason"], r
        assert sh("cat note")["output"] == "1"

    @check
    def without_persistence():
        cleanup_vm("default")
        os.environ["TERMINAL_CONTAINER_PERSISTENT"] = "false"
        assert "No such file" in sh("cat note")["output"]
        sh("echo 2 > note2")
        box = backend().box
        cleanup_vm("default")
        assert box.id not in running(), "it still runs"
        out, took = timed("ls")
        assert "a new, empty sandbox" in out and "note2" not in out, out
        crash()
        assert "background processes and all files" in sh("ls")["output"]
        cleanup_vm("default")
        del os.environ["TERMINAL_CONTAINER_PERSISTENT"]
        assert sh("cat note")["output"].endswith("1"), "the persistent one lost its files"
        return f"first command in a new one: {took}"

    @check
    def agent_turns():  # and the sandbox must survive the end of the first
        script = [("terminal", {"command": "echo from-turn-1 > note; id -un"}),
                  ("write_file", {"path": "/home/user/a.py", "content": "print(6 * 7)\n"}),
                  ("terminal", {"command": "python3 a.py"}), None,
                  ("terminal", {"command": "cat note"}), None]
        seen = []

        class Model(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                call = None
                if request.get("tools"):  # others are side questions, such as a title for the chat
                    seen.append(str(request["messages"][-1]["content"]))
                    call = script.pop(0)
                message = {"role": "assistant", "content": None if call else "done"}
                if call:
                    message["tool_calls"] = [{"index": 0, "id": f"call{len(seen)}", "type": "function",
                                              "function": {"name": call[0], "arguments": json.dumps(call[1])}}]
                choice = {"index": 0, "finish_reason": "tool_calls" if call else "stop"}
                answer = {"id": "x", "created": 0, "model": "fake"}
                self.send_response(200)
                if request.get("stream"):
                    body = "data: " + json.dumps({**answer, "object": "chat.completion.chunk", "choices": [{**choice, "delta": message}]})
                    body += "\n\ndata: [DONE]\n\n"
                    self.send_header("Content-Type", "text/event-stream")
                else:
                    body = json.dumps({**answer, "object": "chat.completion", "choices": [{**choice, "message": message}]})
                    self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body.encode())

        server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        agent = AIAgent(base_url=f"http://127.0.0.1:{server.server_port}/v1", api_key="none", model="fake",
                        provider="custom", quiet_mode=True)
        r = agent.run_conversation("first")
        r = agent.run_conversation("second", conversation_history=r["messages"])
        assert r["final_response"] == "done" and not script, (r["final_response"], script)
        assert "user" in seen[1] and "42" in seen[3] and "from-turn-1" in seen[5], seen

    @check
    def clean_up():
        cleanup_all_environments()
        made = Path(os.environ["SANDBOXES"])
        ids, names = map(set, zip(*(line.split(" ") for line in made.read_text().splitlines())))
        assert names & {s["name"] for s in sandboxd.saved()}, "nothing was saved"
        remove(made)
        left = ids & running() | names & {s["name"] for s in sandboxd.saved()}
        assert not left, f"left: {left}"
        return f"{len(ids)} sandboxes, {len(names - {''})} names"

    if failed:
        sys.exit(f"FAILED: {', '.join(failed)}")
    print("all good")


if __name__ == "__main__":
    sys.exit({"inside": inside, "second": second}[sys.argv[1]](*sys.argv[2:]) if sys.argv[1:] else main())
