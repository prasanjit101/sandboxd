#!/usr/bin/env python3
"""Benchmarks. Lower is better everywhere. Each run is added to bench.jsonl and compared with the one before.

    tests/bench.py                       # 2 to 3 minutes
    tests/bench.py --note "new gVisor"   # says in the history what changed
    tests/bench.py --net                 # also real downloads, which vary with the internet
    tests/bench.py --docker              # also plain Docker with the same files and limits, 3 minutes more
    tests/bench.py --build "build job"   # only a real build, which others publish numbers for. Up to 15 minutes
    tests/bench.py git files             # only what has "git" or "files" in its name

To add a workload, add a line to WORK or NET. Changing an existing one makes its history meaningless, so rename it.
"""
import argparse, hashlib, http.client, json, os, platform, re, signal, socket, statistics, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

root = Path(__file__).resolve().parents[1]
os.environ["SANDBOXD_TOKEN"] = re.search("^SANDBOXD_TOKEN=(.*)", (root / ".env").read_text(), re.M)[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(root / "python"))
from sandboxd import Sandbox, forget

HISTORY = root / "tests/bench.jsonl"
FILES = """mkdir d; python3 -c 'for i in range(5000): open(f"d/{i}", "w").write(f"line {i}\\n" * 50)'"""
COMMIT = "cd d; git init -q; git add .; git -c user.name=a -c user.email=a@b commit -qm x"

# Name: (preparation, measured command). Each runs in a new empty folder.
WORK = {
    "start node": ("", "node -e 1"),
    "start 200 processes": ("", "for i in $(seq 200); do /bin/true; done"),
    "cpu: python loop": ("", "python3 -c 's = 0\nfor i in range(20_000_000): s += i * i'"),
    "compile c++": ("printf '#include <iostream>\n#include <regex>\nint main() { std::cout << 1; }' >a.cpp", "g++ -O2 a.cpp"),
    "write 5000 files": ("", FILES),
    "read 5000 files": (FILES, "cat d/* >/dev/null"),
    "search 5000 files": (FILES, "rg -c 'line 49' d >/dev/null"),
    "git commit 5000 files": (FILES, COMMIT),
    "git status 5000 files": (f"{FILES}; ({COMMIT})", "git -C d status --short"),
    "write 500 MB file": ("", "head -c 500M /dev/zero >big"),
    "pytest, one test": ("echo 'def test(): pass' >test_a.py", "pytest -q"),
}
NET = {
    "npm install express": ("npm init -y", "npm install express@5.1.0 --cache ./cache"),
    "uv install pandas": ("uv venv v", "UV_CACHE_DIR=./cache uv pip install -p v pandas==2.3.3"),
    "git clone flask": ("", "git clone --depth 1 -b 3.1.2 https://github.com/pallets/flask"),
}

# The build job of https://aimultiple.com/ai-agent-sandbox, which measures hosted sandboxes with it. Don't change it: it is only
# worth something as long as it is the same as theirs. One new sandbox, step after step, each once.
BUILD = {
    "build job: install": """
        curl -fsSL https://nodejs.org/dist/v24.22.3/node-v24.22.3-linux-x64.tar.xz -o node.txz
        curl -fsSL https://github.com/markedjs/marked/archive/refs/tags/v18.3.0.tar.gz -o marked.tgz
        mkdir node marked; tar -xJf node.txz -C node --strip-components=1; tar -xzf marked.tgz -C marked --strip-components=1
        cd marked; npm ci""",
    "build job: build": "cd marked; npm run build",
    "build job: tests, 3 times": "cd marked; for i in 1 2 3; do npm test; done",
}
BUILD_LIMIT = 600  # seconds for each step. The tests take 300 with 1 CPU, the slowest of theirs 107


class Docker:
    """The same calls as Sandbox, for a container with the same files and limits."""

    def __init__(self, allow=""):
        self.id = self._send("POST", "create", {
            "Image": "sandboxd-bench", "User": "1000", "WorkingDir": "/home/user", "Cmd": ["sleep", "infinity"],
            "Env": ["HOME=/home/user", "PATH=/usr/local/bin:/usr/bin:/bin"],
            "HostConfig": {"Memory": 1 << 30, "MemorySwap": 1 << 30, "NanoCpus": 10**9, "PidsLimit": 1024,
                           "Init": True, "NetworkMode": "bridge" if allow else "none"}})["Id"]
        self._send("POST", f"{self.id}/start")

    def _send(self, method, path, body=None, kind="containers"):
        c = http.client.HTTPConnection("docker", timeout=300)
        c.sock = socket.socket(socket.AF_UNIX)
        c.sock.connect("/var/run/docker.sock")
        c.request(method, f"/{kind}/{path}", json.dumps(body or {}), {"Content-Type": "application/json"})
        r = c.getresponse()
        data = r.read()
        assert r.status < 400, data
        return json.loads(data) if data.startswith(b"{") else None

    def run(self, cmd, timeout_s=0):
        id = self._send("POST", f"{self.id}/exec", {"Cmd": ["bash", "-c", cmd], "AttachStdout": True, "AttachStderr": True})["Id"]
        self._send("POST", f"{id}/start", {"Detach": False}, "exec")
        self.exit_code = self._send("GET", f"{id}/json", kind="exec")["ExitCode"]
        return self

    def python(self, code):
        return self.run(f"python3 -c '{code}'")

    def delete(self):
        self._send("DELETE", f"{self.id}?force=1")


def ms(f, n, before=lambda: None):
    times = []
    for _ in range(n):
        arg = before()
        start = time.perf_counter()
        f(*[arg] * (arg is not None))
        times.append((time.perf_counter() - start) * 1000)
    return statistics.median(times)


def measure(new, net, wanted):
    """Yields names and values."""
    boxes = []

    def create_and_run():
        boxes.append(new())
        boxes[-1].run("true")

    def clear(pause=0):
        while boxes:
            boxes.pop().delete()
        time.sleep(pause)

    box = new("packages") if net else new()
    box.run("true")
    ours = new is Sandbox
    basics = {
        "create + first command": lambda: ms(create_and_run, 15, lambda: clear(0.6)),
        "create + first command, none ready": lambda: ms(create_and_run, 8),
        "10 created at once": lambda: ms(lambda: boxes.extend(pool.map(lambda _: new(), range(10))), 3, lambda: clear(1)),
        "command": lambda: ms(lambda: box.run("true"), 100),
        "command, 10 sandboxes at once": lambda: ms(lambda: list(pool.map(lambda b: b.run("true"), boxes)), 30) / 10,
        "python": lambda: ms(lambda: box.python("print(1)"), 50),
        "delete": lambda: ms(lambda: boxes.pop().delete(), len(boxes)),
    }
    if ours:
        basics["10 commands at once in one sandbox"] = lambda: ms(lambda: list(pool.map(box.run, ["true"] * 10)), 20) / 10
        basics["write 1 MB file through the api"] = lambda: ms(lambda: box.write("f", bytes(1 << 20)), 30)
        basics["read 1 MB file through the api"] = lambda: ms(lambda: box.read("f"), 30)
    def burst():
        """Like "10 created at once", but how long each of them takes until it has run something."""
        def one(_):
            start = time.perf_counter()
            boxes.append(b := new())
            b.run("true")
            return (time.perf_counter() - start) * 1000

        times = []
        for _ in range(4):
            clear(1)
            times += pool.map(one, range(10))
        clear()
        return statistics.median(times)

    basics["create + first command, each of 10 at once"] = burst  # after "delete", which uses up the ones before
    # These need what the ones before them made
    needs = {"command, 10 sandboxes at once": "10 created at once", "delete": "10 created at once",
             "read 1 MB file through the api": "write 1 MB file through the api"}
    with ThreadPoolExecutor(10) as pool:
        chosen = [n for n in basics if wanted(n)]
        for name, f in basics.items():
            if name in chosen or name in [needs.get(c) for c in chosen]:
                value = f()
                if name in chosen:
                    yield name, value
    clear()

    def workload(prepare, cmd):
        def fresh():
            box.run(f"rm -rf ~/w; mkdir ~/w; cd ~/w; {prepare or ':'}", timeout_s=120)

        def work():
            r = box.run(f"cd ~/w; {cmd}", timeout_s=300)
            assert r.exit_code == 0, (cmd, r)

        return ms(work, 3, fresh)

    for name, w in {**WORK, **(NET if net else {})}.items():
        if wanted(name):
            yield name, workload(*w)
    box.delete()


def build_job(new, wanted):
    """Yields names and values. None is a step that failed or took too long, the ones after it are left out.

    marked's tests fail when a single one takes a second, which happens in slow sandboxes. AIMultiple counts that as failed too.
    """
    if not any(map(wanted, BUILD)):
        return
    box = new("packages")
    try:
        for name, cmd in BUILD.items():
            start = time.perf_counter()
            r = box.run(f"set -e; export PATH=~/node/bin:$PATH; cd ~; {cmd}", timeout_s=BUILD_LIMIT)
            took = (time.perf_counter() - start) * 1000
            yield name, took if r.exit_code == 0 else None
            if r.exit_code != 0:
                why = re.findall("(?:Error|ERR!|fatal|curl:).*", getattr(r, "stdout", "") + getattr(r, "stderr", ""))
                return print(f"  after {took / 1000:.0f} s, exit code {r.exit_code}: {why[-1][:150] if why else ''}")
    finally:
        box.delete()


def saves(wanted):
    """Yields names and values, for a sandbox with nothing in it and one with 5000 files."""
    for label, prepare in ("empty", "true"), ("5000 files", FILES):
        names = [f"{what}, {label}" for what in ("end and save", "start from a save", "copy a running one")]
        if any(map(wanted, names)):
            save = f"bench-{os.getpid()}"
            boxes = [Sandbox(name=save)]
            boxes[0].run(prepare)
            end = lambda: boxes.pop().delete()
            def start():
                boxes.append(Sandbox(name=save))
                boxes[0].run("true")

            copy = lambda: Sandbox(copy_of=save)
            copies = []
            try:
                values = [
                    ms(end, 5, lambda: None if boxes else start()),
                    ms(start, 5, lambda: end() if boxes else None),
                    ms(lambda: copies.append(copy()), 5),
                ]
            finally:
                for c in copies:
                    c.delete()
                forget(save)
            yield from (nv for nv in zip(names, values) if wanted(nv[0]))


def idle_memory():
    boxes = [Sandbox() for _ in range(5)]
    for b in boxes:
        b.run("true")
    time.sleep(2)
    used = [int(Path(f"/sys/fs/cgroup/system.slice/sandboxd.service/{b.id}/memory.current").read_text()) for b in boxes]
    for b in boxes:
        b.delete()
    return statistics.median(used) / (1 << 20)


def main():
    args = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    args.add_argument("names", nargs="*")
    args.add_argument("--net", action="store_true")
    args.add_argument("--docker", action="store_true")
    args.add_argument("--build", action="store_true")
    args.add_argument("--note", default="")
    args = args.parse_args()

    def wanted(name):
        return not args.names or any(n in name for n in args.names)

    run = {
        "when": datetime.now().isoformat(" ", "minutes"), "host": platform.node(), "note": args.note,
        "build": hashlib.sha256((root / "target/release/sandboxd").read_bytes()).hexdigest()[:8],
        "gvisor": subprocess.run([root / "gvisor/runsc", "--version"], capture_output=True, text=True).stdout.split()[2],
        "load": os.getloadavg()[0], "sandboxd": {}, "docker": {}}
    before = [json.loads(line) for line in HISTORY.read_text().splitlines()] if HISTORY.exists() else []
    before = [b for b in before if b["host"] == run["host"]]
    if run["load"] > 1:
        print(f"The server is busy (load {run['load']:.1f}), expect noise.\n")

    if args.docker:
        print("measuring Docker first ...", flush=True)
        subprocess.run(f"tar -C {root}/rootfs -c . | docker import - sandboxd-bench", shell=True, check=True, stdout=subprocess.DEVNULL)
        try:
            run["docker"] = dict(measure(Docker, args.net, wanted))
            if args.build:
                run["docker"].update(build_job(Docker, wanted))
        finally:
            subprocess.run("docker ps -aqf ancestor=sandboxd-bench | xargs -r docker rm -f; docker rmi sandboxd-bench",
                           shell=True, stdout=subprocess.DEVNULL)

    def last(kind, name):
        return next((b[kind][name] for b in reversed(before) if name in b[kind]), None)

    print(f"{'milliseconds, median':42} {'now':>8} {'last':>8} {'change':>8} {'docker':>8}")

    def show(name, value):
        run["sandboxd"][name] = value and round(value, 2)
        if value is None:
            return print(f"{name:42}   failed", flush=True)
        old, docker = last("sandboxd", name), run["docker"].get(name) or last("docker", name)
        change = value / old - 1 if old else 0
        print(f"{name:42} {value:8.1f} {f'{old:.1f}' if old else '':>8} {f'{change:+.0%}' if old else '':>8} "
              f"{f'{docker:.1f}' if docker else '':>8}{'  <- slower' if change > 0.3 else ''}", flush=True)

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))  # so that `finally` runs
    try:
        for name, value in measure(Sandbox, args.net, wanted):
            show(name, value)
        for name, value in saves(wanted):
            show(name, value)
        for name, value in build_job(Sandbox, wanted) if args.build else ():
            show(name, value)
        if wanted("idle memory (MB)"):
            show("idle memory (MB)", idle_memory())
    finally:  # keeps what was measured when interrupted
        run["docker"] = {k: v and round(v, 2) for k, v in run["docker"].items()}
        if run["sandboxd"]:
            with HISTORY.open("a") as f:
                f.write(json.dumps(run) + "\n")


main()
