#!/usr/bin/env python3
"""Checks that the running service works, in about two minutes. Needs root, to read .env.

With --full, four minutes more. That restarts the service, which ends the sandboxes of others that have no name.

Speed is measured by bench.py.
"""
import http.client, json, os, random, re, shutil, sys, threading, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

root = Path(__file__).resolve().parents[1]
token = re.search("^SANDBOXD_TOKEN=(.*)", (root / ".env").read_text(), re.M)[1]


def api(method, path, body=None, token=token, timeout=60):
    c = http.client.HTTPConnection("127.0.0.1", 8030, timeout=timeout)
    if isinstance(body, dict):
        body = json.dumps(body)
    c.request(method, path, body, {"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    r = c.getresponse()
    data = r.read()
    return r.status, json.loads(data) if r.headers.get("Content-Type") == "application/json" else data


def new(query=""):
    status, r = api("POST", "/sandboxes" + query)
    assert status == 200, (status, r)
    return "/sandboxes/" + r["id"]


def run(sb, **req):
    status, r = api("POST", sb + "/exec", req)
    assert status == 200, (status, r)
    return r


assert api("GET", "/sandboxes", token="x" * 64)[0] == 401
sb = new()

# Commands and Python
r = run(sb, cmd="echo hi; echo oops >&2; exit 3")
assert (r["exit_code"], r["stdout"], r["stderr"]) == (3, "hi\n", "oops\n"), r
r = run(sb, python="import sys; print(6 * 7); sys.exit(4)")
assert (r["exit_code"], r["stdout"]) == (4, "42\n"), r
r = run(sb, python="def f():\n  1/0\nf()")
assert r["exit_code"] == 1 and "ZeroDivisionError" in r["stderr"] and "PID 1" not in r["stderr"], r
assert run(sb, python="import multiprocessing as m; m.Lock()")["exit_code"] == 0  # needs /dev/shm
assert run(sb, cmd="python3 -V && node -v && git --version && rg --version && uv -V && pnpm -v && yarn -v && pytest -V && tmux -V")["exit_code"] == 0
r = run(sb, cmd="yes | head -c 3000000; echo end")
assert r["truncated"] and r["stdout"].endswith("end\n") and len(r["stdout"]) == 1 << 20
assert api("POST", sb + "/exec", {})[0] == 400
for req in {"cmd": 'pwd; echo "$X"'}, {"python": "import os; print(os.getcwd(), os.environ['X'], sep='\\n')"}:
    assert run(sb, cwd="/tmp", env={"X": "a 'b' $c"}, **req)["stdout"] == "/tmp\na 'b' $c\n"
assert api("POST", sb + "/exec", {"cmd": "true", "cwd": "nope"})[0] == 400

# Timeouts end the command, not the sandbox. Background processes don't block.
start = time.time()
assert run(sb, cmd="sleep 30", timeout_s=1)["exit_code"] is None
assert run(sb, python="while True: pass", timeout_s=1)["exit_code"] is None
assert run(sb, cmd="sleep 30 & echo $!")["exit_code"] == 0
assert time.time() - start < 5

# `timeout` puts what it runs in a process group of its own
assert run(sb, cmd="timeout 97 sleep 96; echo", timeout_s=1)["exit_code"] is None
assert run(sb, cmd="ps -eo args | grep -c '^sleep 96'")["stdout"] == "0\n"

# Stopping its own Python processes must not end the sandbox
assert run(sb, cmd="python3 -c 'import time; time.sleep(50)' & sleep .5; pkill python3; wait; echo ok")["stdout"] == "ok\n"

# Long jobs, as the README does them
start_job = "setsid bash -c '%s; echo $? >job.exit' >job.log 2>&1 & echo $!"
run(sb, cmd=start_job % "echo hi; sleep 1; (exit 5)")
assert run(sb, cmd="sleep .3; cat job.log job.exit")["stdout"] == "hi\n"
assert run(sb, cmd="sleep 1.5; cat job.log job.exit; rm job.exit")["stdout"] == "hi\n5\n"
job = run(sb, cmd=start_job % "sleep 77")["stdout"].strip()
count = "ps -eo args | grep -xc 'sleep 77'"
assert run(sb, cmd=f"{count}; kill -- -{job}; sleep .3; {count}")["stdout"] == "1\n0\n"
job = run(sb, cmd=start_job % "sleep 1")["stdout"].strip()
assert run(sb, cmd=f"while kill -0 {job}; do sleep .1; done", timeout_s=5)["exit_code"] == 0

# Hanging up stops the command, and must not shift the answers of later calls
start = time.time()
for i in range(20):
    try:
        api("POST", sb + "/exec", {"cmd": f"sleep {i / 100}; echo stale; sleep {i * 5}.5"}, timeout=0.1)
    except TimeoutError:
        pass
    assert run(sb, cmd=f"echo {i}")["stdout"] == f"{i}\n"
assert run(sb, cmd="ps -eo args | grep -c '^sleep .*[.]5$'")["stdout"] == "0\n"
assert time.time() - start < 10

# Calls run in parallel, and stopping one leaves the others alone
def hang_up():
    try:
        api("POST", sb + "/exec", {"cmd": "sleep 50"}, timeout=0.3)
    except TimeoutError:
        pass


start = time.time()
answers = {}
threads = [threading.Thread(target=hang_up)]
for i in range(20):
    req = {"cmd": f"sleep 1; echo {i}"} if i % 2 else {"python": f"import time; time.sleep(1); print({i})"}
    threads.append(threading.Thread(target=lambda i=i, req=req: answers.update({i: run(sb, **req)["stdout"]})))
threads.append(threading.Thread(target=lambda: answers.update(late=run(sb, cmd="sleep 50", timeout_s=2)["exit_code"])))
for t in threads:
    t.start()
for t in threads:
    t.join()
assert answers == {**{i: f"{i}\n" for i in range(20)}, "late": None}, answers
assert time.time() - start < 5

# Files
blob = bytes(range(256)) * 4096
assert api("PUT", sb + "/files?path=a/b.bin", blob)[0] == 204
assert api("GET", sb + "/files?path=/home/user/a/b.bin") == (200, blob)
assert api("GET", sb + "/files?path=nope")[0] == 400
assert api("GET", sb + "/files?path=/dev/zero")[0] == 400

# Isolation: no network, no privileges, nothing shared
assert run(sb, cmd="curl --noproxy '*' -sm 3 http://1.1.1.1 || curl --noproxy '*' -sm 3 http://127.0.0.1:8030")["exit_code"] != 0
assert run(sb, cmd="id -u")["stdout"] == "1000\n"
assert run(sb, cmd="touch /home/user/mine /tmp/mine")["exit_code"] == 0
other = new()
assert run(other, cmd="ls /home/user/mine /tmp/mine")["exit_code"] == 2
assert not (root / "rootfs/home/user/mine").exists()

# Internet: none by default, then only what was allowed, and never this machine
def reach(sb, url):
    return run(sb, cmd=f"curl --noproxy '' -s -m 15 -o /dev/null -w '%{{http_connect}}' https://{url}")["stdout"]


assert reach(sb, "pypi.org") == "403"
web = new("?allow=packages,*.example.com")
assert [reach(web, h) for h in ("pypi.org", "www.example.com", "example.com")] == ["200", "200", "403"]
r = run(web, cmd="pip install -q six")
assert r["exit_code"] == 0, r
assert run(web, python="import six")["exit_code"] == 0
everything = new("?allow=*")
for host in "127.0.0.1", "[::ffff:127.0.0.1]", "169.254.169.254", "10.0.0.1", "localtest.me":
    assert reach(everything, host) == "403", host
assert api("POST", "/sandboxes?allow=https://pypi.org/")[0] == 400
assert api("DELETE", web)[0] == api("DELETE", everything)[0] == 204

# No process of a sandbox on this side knows our key, if somebody gets that far
pids = [p for f in Path("/sys/fs/cgroup/system.slice/sandboxd.service").glob("*/cgroup.procs") for p in f.read_text().split()]
environments = [Path(f"/proc/{p}/environ").read_bytes() for p in pids if Path(f"/proc/{p}").exists()]
assert len(environments) > 3 and not any(token.encode() in e for e in environments)

# Limits: a full disk can be cleaned up, running out of memory costs only that sandbox
r = run(other, cmd="dd if=/dev/zero of=/tmp/big bs=1M count=3000", timeout_s=120)
assert "disk is full" in r["stderr"], r
assert run(other, cmd="rm /tmp/big && echo ok > small && cat small")["stdout"] == "ok\n"
# A program with 460 MB, next to others whose files are in the sandbox. gVisor's own memory counts for the sandbox too. With a
# limit of 512 MB nothing was left for files, they were read again and again, and what takes 3 seconds took minutes.
hungry = new()
r = run(hungry, python="""import shutil, subprocess
shutil.copy(shutil.which("node"), "mynode")
x = b"1" * (460 << 20)
for _ in range(10): subprocess.run(["./mynode", "-e", "1"], check=True)""", timeout_s=15)
assert r["exit_code"] == 0, r
# Two processors: with one, npm and the like take twice as long. Less than 2 here, as others may be busy. Not measured inside,
# as gVisor also counts the time in which a sandbox has to stand still.
usage = Path("/sys/fs/cgroup/system.slice/sandboxd.service", hungry.split("/")[-1], "cpu.stat")
before, start = int(usage.read_text().split()[1]), time.time()
run(hungry, cmd="for i in 1 2; do timeout 3 python3 -c 'while 1: pass' & done; wait")
used_cpus = (int(usage.read_text().split()[1]) - before) / 1e6 / (time.time() - start)
assert used_cpus > 1.3, used_cpus
assert api("DELETE", hungry)[0] == 204
assert api("POST", other + "/exec", {"python": "x = b'1' * (1 << 30)"})[0] == 410
assert api("POST", other + "/exec", {"cmd": "true"})[0] == 404
assert run(sb, cmd="echo alive")["stdout"] == "alive\n"

# Deleting interrupts a running command. Unused sandboxes expire.
busy = new()
answer = []
t = threading.Thread(target=lambda: answer.append(api("POST", busy + "/exec", {"cmd": "sleep 50"})[0]))
t.start()
time.sleep(0.5)
assert api("DELETE", busy)[0] == 204
t.join(5)
assert answer == [410], answer
short = new("?ttl_s=1")
time.sleep(8)
assert api("POST", short + "/exec", {"cmd": "true"})[0] == 404

# The Python client. An agent's tools survive losing their sandbox
os.environ["SANDBOXD_TOKEN"] = token
sys.dont_write_bytecode = True
sys.path.insert(0, str(root / "python"))
import sandboxd

with sandboxd.Sandbox() as box:
    box.write("x", "1")
    assert box.read("x") == b"1" and box.run("cat x; exit 2") == sandboxd.Result(2, "1", "", False)
try:
    box.run("true")
    assert False, "should be gone"
except sandboxd.SandboxGone:
    pass
bash, python = sandboxd.tools()
assert bash("echo a >&2; echo b; false") == "a\nb\n\n[exit code 1]" and "stopped" in bash("sleep 9", 1)
# What died with the sandbox is not run again, what came after its end is
assert "died while this ran" in python("x = b'1' * (1 << 30)") and python("print(1)") == "1\n\n[exit code 0]"
bash, _ = sandboxd.tools(ttl_s=1)
bash("echo 1 >f")
time.sleep(8)
assert "had ended" in bash("ls") and "f" not in bash("ls").splitlines()
# The first calls in parallel share one sandbox
bash, _ = sandboxd.tools()
with ThreadPoolExecutor(8) as pool:
    list(pool.map(lambda i: bash(f"touch par{i}"), range(8)))
assert bash("ls | grep -c par").startswith("8\n")

# Named sandboxes keep their files, exactly
name = "check-" + os.urandom(4).hex()
make = """mkdir -p p/empty; cd p; echo 1 >a; chmod 640 a; ln -s a link; ln a hard; touch -d '2001-02-03 04:05:06.789' old
echo t >/tmp/t; rm /usr/bin/jq 2>/dev/null || true; printf x >"$(printf 'odd\\377 \\n')"; truncate -s 50M sparse"""
look = "cd p; stat -c '%n %a %s %h %Y %F' * | cat -v; stat -c %y old; cat link /tmp/t; md5sum sparse"
try:
    box = sandboxd.Sandbox(name=name)
    assert box.files == "new" and box.run(make).exit_code == 0
    same = sandboxd.Sandbox(name=name)
    assert (same.id, same.files) == (box.id, "running")
    was = box.run(look)
    assert was.exit_code == 0 and "789" in was.stdout, was
    box.delete()
    assert name in [s["name"] for s in sandboxd.saved()]
    box = sandboxd.Sandbox(name=name)
    assert box.files == "saved" and box.run(look) == was, (was, box.run(look))
    # Copies have the present files, also those of a running one, and are independent
    box.run("echo 2 >p/a; sleep 600 >/dev/null 2>&1 &")
    with ThreadPoolExecutor(3) as pool:
        copies = list(pool.map(lambda _: sandboxd.Sandbox(copy_of=name), range(3)))
    for i, c in enumerate(copies):
        assert c.files == "saved" and c.run(f"cat p/a; echo copy{i} >p/a").stdout == "2\n"
    assert box.run("cat p/a; pgrep -c sleep").stdout == "2\n1\n"
    assert copies[1].run("cat p/a").stdout == "copy1\n"
    for c in copies:
        c.delete()
    assert api("POST", f"/sandboxes?name={name}&copy_of={name}")[0] == 409
    assert api("POST", f"/sandboxes?copy_of={name}-no")[0] == 404
    for bad in "", "a/b", "..", "a.b", "x" * 65, "%2e%2e%2fx":
        assert api("POST", "/sandboxes?name=" + bad)[0] == 400, bad
        assert api("POST", "/sandboxes?copy_of=" + bad)[0] == 400, bad
    # Many starts and ends of one name at once
    with ThreadPoolExecutor(8) as pool:
        def again(i):
            b = sandboxd.Sandbox(name=name)
            if i % 2:
                b.delete()
            return b.files
        assert "new" not in list(pool.map(again, range(16)))
    assert sandboxd.Sandbox(name=name).run("cat p/a").stdout == "2\n"
    # It expires: saved. It dies: as it was when last saved
    box = sandboxd.Sandbox(name=name)
    box.delete()
    box = sandboxd.Sandbox(name=name, ttl_s=1)
    box.run("echo expired >p/a")
    time.sleep(8)
    box = sandboxd.Sandbox(name=name)
    assert box.files == "saved" and box.run("cat p/a").stdout == "expired\n"
    box.run("echo kept >p/a; head -c 3G /dev/zero >big")  # a full disk can be saved too
    # A short command while that takes its time to be saved
    with ThreadPoolExecutor(2) as pool:
        copy = pool.submit(lambda: sandboxd.Sandbox(copy_of=name))
        time.sleep(1)
        assert box.run("true", timeout_s=1).exit_code in (0, None)
        copy.result().delete()
    time.sleep(42)
    try:
        box.python("open('p/a', 'w').write('too late'); x = b'1' * (1 << 30)")
        assert False, "should have died"
    except sandboxd.SandboxGone:
        pass
    box = sandboxd.Sandbox(name=name)
    r = box.run("cat p/a; rm big; echo ok >b; cat b")
    assert box.files == "saved" and r.stdout == "kept\nok\n", r
    # Used all the time, it is saved all the same
    for i in range(10):
        box.run(f"echo {i} >steady")
        time.sleep(4)
    # One that died while nothing ran in it is not handed out again
    box.run("python3 -c 'import time; time.sleep(1); x = b\"1\" * (1 << 30)' >/dev/null 2>&1 &")
    time.sleep(10)
    box = sandboxd.Sandbox(name=name)
    r = box.run("cat steady")
    assert box.files == "saved" and r.stdout.strip().isdigit(), (box.files, r)
    # What a command did is either saved, or the command failed
    for wait in 0, 0.1, 0.2, 0.4, 0.6:
        with ThreadPoolExecutor(1) as pool:
            late = pool.submit(lambda: box.run("rm -f late; sleep .4; echo x >late; cat late").stdout)
            time.sleep(wait)
            box.delete()
            try:
                told = late.result() == "x\n"
            except sandboxd.SandboxGone:
                told = False
        box = sandboxd.Sandbox(name=name)
        assert not told or box.run("cat late").stdout == "x\n", wait
    # Two that end it at once
    with ThreadPoolExecutor(2) as pool:
        ends = list(pool.map(lambda _: api("DELETE", "/sandboxes/" + box.id)[0], range(2)))
    assert set(ends) <= {204, 404} and 204 in ends, ends
    box = sandboxd.Sandbox(name=name)
    box.run("echo not wanted >p/a")
    box.delete(save=False)
    box = sandboxd.Sandbox(name=name)
    assert box.run("cat p/a").stdout == "kept\n"
    # `allow` can't change while it runs
    assert api("POST", f"/sandboxes?name={name}&allow=packages")[0] == 409
    if "--full" in sys.argv:
        # Too many files to save: the user is told, the sandbox and the last good save stay
        box.run("""cd p; python3 -c 'import os
for i in range(400_000):
    if i % 1000 == 0: os.mkdir(f"m{i}"); d = f"m{i}"
    open(f"{d}/{i}", "w").close()'""", timeout_s=600)
        try:
            box.delete()
            assert False, "can't have been saved"
        except sandboxd.SandboxError as e:
            assert e.status == 507, e
        assert box.run("cat p/a; rm -rf p/m*").stdout == "kept\n"
        box.delete()
        box = sandboxd.Sandbox(name=name)
        assert box.run("cat p/a; ls p | grep -c ^m").stdout == "kept\n0\n"
        # Stopping while one is ending, and while another is used
        box.run("echo ok >b; echo 0 >count")
        box2 = sandboxd.Sandbox(name=name + "-2")
        box2.run("head -c 300M /dev/urandom >r; echo two >b")
        with ThreadPoolExecutor(2) as pool:
            pool.submit(box2.delete)
            time.sleep(0.2)
            stop = pool.submit(os.system, "systemctl restart sandboxd")
            written = 0
            while not stop.done():
                try:
                    box.run(f"echo {written + 1} >count")
                    written += 1
                except (OSError, http.client.HTTPException, sandboxd.SandboxError):
                    time.sleep(0.05)
            assert stop.result() == 0
        time.sleep(1)
        box2 = sandboxd.Sandbox(name=name + "-2")
        assert (box2.files, box2.run("cat b").stdout) == ("saved", "two\n")
        sandboxd.forget(name + "-2")
        box = sandboxd.Sandbox(name=name)
        assert int(box.run("cat count").stdout) >= written, written
        count = lambda: sum(d["sandboxes"] for d in sandboxd.usage()["main"].values())
        made = count()
        assert os.system("systemctl restart sandboxd") == 0
        time.sleep(1)
        assert count() >= made > 10
        box = sandboxd.Sandbox(name=name)
        assert box.files == "saved" and box.run("cat p/a b").stdout == "kept\nok\n"
        sb = new()  # had no name
finally:
    sandboxd.forget(name)
assert name not in [s["name"] for s in sandboxd.saved()]
assert api("DELETE", "/saved/" + name)[0] == 404

# Several users: each sees only their own sandboxes, up to their limit. `users` counts at once
users = root / "users"
for who in "alice", "bob", "carol":  # left by a run that failed
    shutil.rmtree(f"/var/lib/sandboxd/saved/check-{who}", ignore_errors=True)
before = users.read_text() if users.exists() else None
alice, bob = os.urandom(20).hex(), os.urandom(20).hex()  # real keys for a moment, perhaps on a public server
users.touch(0o600)
users.write_text((before or "") + f"check-alice 2 packages 1000 {alice}\ncheck-bob 1 none 1000 {bob}\n")
try:
    theirs = "/sandboxes/" + api("POST", "/sandboxes?allow=packages", token=alice)[1]["id"]
    assert api("POST", theirs + "/exec", {"cmd": "echo secret >f"}, token=alice)[0] == 200
    for path in theirs, theirs.replace(theirs[11], f"%{ord(theirs[11]):x}", 1):
        for other in bob, token:
            assert api("POST", path + "/exec", {"cmd": "cat f"}, token=other)[0] == 404
            assert api("GET", path + "/files?path=f", token=other)[0] == 404
            assert api("PUT", path + "/files?path=f", b"x", token=other)[0] == 404
            assert api("DELETE", path, token=other)[0] == 404
    assert api("DELETE", theirs, token=alice)[0] == 204
    theirs = "/sandboxes/" + api("POST", "/sandboxes?name=plan", token=alice)[1]["id"]
    assert api("PUT", theirs + "/files?path=f", b"secret", token=alice)[0] == 204
    for other in bob, token:
        assert api("POST", "/sandboxes?copy_of=plan", token=other)[0] == 404
        assert api("DELETE", "/saved/plan", token=other)[0] == 404
        assert "plan" not in str(api("GET", "/saved", token=other)[1])
    s = api("POST", "/sandboxes?name=plan", token=bob)[1]
    assert s["files"] == "new" and api("DELETE", "/sandboxes/" + s["id"], token=bob)[0] == 204
    assert api("GET", "/sandboxes", token=bob) == (200, [])
    assert len(api("GET", "/sandboxes", token=alice)[1]) == 1
    for who, allow in (alice, "*"), (alice, "packages,example.com"), (bob, "packages"):
        assert api("POST", "/sandboxes?allow=" + allow, token=who)[0] == 403
    with ThreadPoolExecutor(6) as pool:
        got = list(pool.map(lambda _: api("POST", "/sandboxes", token=alice), range(6)))
    assert sorted(s for s, _ in got) == [200] + [429] * 5, got
    for s in api("GET", "/sandboxes", token=alice)[1]:
        assert api("DELETE", "/sandboxes/" + s["id"], token=alice)[0] == 204
    # Copies count from the start, and too many saves are refused without losing anything
    with ThreadPoolExecutor(6) as pool:
        got = list(pool.map(lambda _: api("POST", "/sandboxes?copy_of=plan", token=alice), range(6)))
    assert sorted(s for s, _ in got) == [200] * 2 + [429] * 4, got
    for s in api("GET", "/sandboxes", token=alice)[1]:
        api("DELETE", "/sandboxes/" + s["id"], token=alice)
    big = Path("/var/lib/sandboxd/saved/check-alice/big.tar.zst")
    theirs = "/sandboxes/" + api("POST", "/sandboxes?name=plan", token=alice)[1]["id"]
    with big.open("wb") as f:
        f.truncate(6 << 30)
    assert api("DELETE", theirs, token=alice)[0] == 507
    assert api("POST", "/sandboxes?name=another", token=alice)[0] == 507
    assert api("POST", "/sandboxes?copy_of=no-such", token=alice)[0] == 404
    assert api("GET", theirs + "/files?path=f", token=alice) == (200, b"secret")
    assert api("DELETE", theirs + "?save=no", token=alice)[0] == 204
    assert api("POST", "/sandboxes?name=plan", token=alice)[0] == 507
    copy = "/sandboxes/" + api("POST", "/sandboxes?copy_of=plan", token=alice)[1]["id"]
    assert api("GET", copy + "/files?path=f", token=alice) == (200, b"secret")
    assert api("DELETE", copy, token=alice)[0] == 204
    assert api("DELETE", "/saved/big", token=alice)[0] == 204
    theirs = "/sandboxes/" + api("POST", "/sandboxes?name=plan", token=alice)[1]["id"]
    assert api("DELETE", theirs, token=alice)[0] == 204
    # What it used is counted, for its owner only
    def used(who, user="check-alice"):
        days = api("GET", "/usage", token=who)[1].get(user, {})
        return {k: sum(d[k] for d in days.values()) for k in next(iter(days.values()), {})}

    before_it = used(alice)
    start = time.time()
    theirs = "/sandboxes/" + api("POST", "/sandboxes?allow=packages", token=alice)[1]["id"]
    burn = "timeout 3 yes >/dev/null; curl -s https://files.pythonhosted.org -o /dev/null; for i in 1 2 3; do curl -s https://pypi.org/simple/boto3/ -o p$i; done; cat p* | wc -c"
    size = int(api("POST", theirs + "/exec", {"cmd": burn}, token=alice)[1]["stdout"])
    now = used(alice)  # also while it runs
    assert now["received_bytes"] - before_it["received_bytes"] > size / 20 > 1000, (before_it, now, size)  # it comes compressed
    assert api("DELETE", theirs, token=alice)[0] == 204
    now, seconds = used(alice), time.time() - start
    more = {k: now[k] - before_it[k] for k in now}
    assert more["sandboxes"] == 1 and 0 < more["sent_bytes"] < more["received_bytes"], more
    assert 3 < more["sandbox_seconds"] <= seconds and 2 < more["cpu_seconds"] < 2 * seconds + 1, (more, seconds)
    assert more["saved_gb_hours"] > 0, more
    assert used(token)["sandbox_seconds"] == now["sandbox_seconds"] and not used(bob), "main sees all, others only their own"
    assert set(api("GET", "/usage", token=bob)[1]) <= {"check-bob"}
    for who in alice, bob:
        assert api("DELETE", "/saved/plan", token=who)[0] == 204
        assert api("GET", "/saved", token=who) == (200, [])
    # Nobody can use up what the others need. An answer counts until it is read, a request also after its client hung up
    theirs, stuck = ("/sandboxes/" + api("POST", "/sandboxes", token=alice)[1]["id"] for _ in range(2))
    assert api("PUT", theirs + "/files?path=big", bytes(16 << 20), token=alice)[0] == 204
    assert api("POST", theirs + "/exec", {"cmd": "x" * (1 << 20)}, token=alice)[0] == 413
    api("POST", stuck + "/exec", {"cmd": "sleep .2 && kill -STOP $(pgrep -f 'python3 -Ic') &"}, token=alice)
    time.sleep(1)
    for _ in range(2):
        try:
            api("PUT", stuck + "/files?path=big", bytes(16 << 20), token=alice, timeout=0.5)
            assert False, "it should be stuck"
        except TimeoutError:
            pass
    unread = [http.client.HTTPConnection("127.0.0.1", 8030) for _ in range(2)]
    for c in unread:
        c.request("GET", theirs + "/files?path=big", headers={"Authorization": f"Bearer {alice}"})
    with ThreadPoolExecutor(64) as pool:
        start = time.time()
        fifth = pool.submit(api, "GET", theirs + "/files?path=big", None, alice)
        time.sleep(0.2)
        assert api("POST", theirs + "/exec", {"cmd": "echo hi"}, token=alice)[0] == 200
        assert api("PUT", sb + "/files?path=big", bytes(16 << 20))[0] == 204  # another user
        assert time.time() - start < 3
        status, why = fifth.result()
        assert status == 429 and b"large files" in why, (status, why[:99])
        for c in unread:
            c.close()
        time.sleep(0.2)
        assert api("GET", theirs + "/files?path=big", token=alice)[0] == 200
        assert api("DELETE", stuck, token=alice)[0] == 204
        time.sleep(1)
        # 48 at once, for a key that allows 2 sandboxes
        calls = [pool.submit(api, "POST", theirs + "/exec", {"cmd": "sleep 3"}, alice) for _ in range(60)]
        time.sleep(1.5)
        assert api("GET", "/sandboxes", token=alice)[0] == 429 and api("GET", "/sandboxes", token=bob)[0] == 200
        assert sorted(c.result()[0] for c in calls) == [200] * 48 + [429] * 12
        # 200 a second
        fast = list(pool.map(lambda _: api("GET", "/sandboxes", token=alice)[0], range(2000)))
        assert set(fast) == {200, 429} and api("GET", "/sandboxes", token=bob)[0] == 200, set(fast)
    time.sleep(1)
    assert api("DELETE", theirs, token=alice)[0] == 204
    # Hours of processor time are limited, also for what runs already
    carol = os.urandom(20).hex()
    others = users.read_text()

    def allow_carol(more):
        hours = (used(token, "check-carol").get("cpu_seconds", 0) + more) / 3600
        users.write_text(others + f"check-carol 2 none {hours:.6f} {carol}\n")

    def wait_for_end(sb):
        for _ in range(12):
            used(token)  # counts now, not only every minute
            time.sleep(1)
            if api("GET", sb + "/files?path=f", token=carol)[0] == 404:
                return True

    allow_carol(3)
    theirs = "/sandboxes/" + api("POST", "/sandboxes?name=mine", token=carol)[1]["id"]
    assert api("PUT", theirs + "/files?path=f", b"kept", token=carol)[0] == 204
    assert not wait_for_end(theirs), "within the limit"
    with ThreadPoolExecutor(1) as pool:
        mining = pool.submit(api, "POST", theirs + "/exec", {"cmd": "timeout 50 yes >/dev/null"}, carol)
        assert wait_for_end(theirs) and mining.result()[0] == 410
    status, why = api("POST", "/sandboxes?name=mine", token=carol)
    assert status == 429 and b"processor time" in why, (status, why)
    allow_carol(1000)
    theirs = "/sandboxes/" + api("POST", "/sandboxes?name=mine", token=carol)[1]["id"]
    assert api("GET", theirs + "/files?path=f", token=carol) == (200, b"kept")
    assert api("POST", theirs + "/exec", {"cmd": "mkfifo p; (timeout 60 yes >/dev/null) >/dev/null 2>&1 &"}, token=carol)[0] == 200
    users.write_text(others + f"check-carol 2 none 0 {carol}\n")  # stops everything at once
    assert wait_for_end(theirs)
    if "--full" in sys.argv:  # what was used on earlier days of the month counts
        earlier = Path(time.strftime("/var/lib/sandboxd/usage/%Y-%m-00.json", time.gmtime()))
        try:
            allow_carol(3600)
            assert api("POST", "/sandboxes?name=mine", token=carol)[0] == 200
            earlier.write_text('{"check-carol": {"cpu_seconds": 3700}}')
            assert os.system("systemctl restart sandboxd") == 0
            time.sleep(1)
            assert api("POST", "/sandboxes?name=mine", token=carol)[0] == 429
        finally:
            earlier.unlink(missing_ok=True)
            assert os.system("systemctl restart sandboxd") == 0
            time.sleep(1)
        sb = new()
    allow_carol(1000)
    assert api("DELETE", "/saved/mine", token=carol)[0] == 204
finally:
    users.write_text(before) if before else users.unlink()
assert api("GET", "/sandboxes", token=alice)[0] == 401

# Interrupting at any moment, also while the command is starting, leaves nothing behind
box = sandboxd.Sandbox()


def interrupt(i):
    delay = random.choice((0, 0.001, 0.003, 0.01, 0.02, 0.04))
    call = (lambda f: box.run("timeout 97 sleep 94; echo", on_connect=f)) if i % 3 else (
        lambda f: box._exec(60, f, python="import subprocess; subprocess.run(['sleep', '94'])"))
    try:
        call(lambda sock: threading.Timer(delay, lambda: sock.shutdown(2)).start())
        assert False, "not interrupted"
    except (OSError, http.client.HTTPException):
        pass


with ThreadPoolExecutor(4) as pool:
    list(pool.map(interrupt, range(120)))
assert box.run("sleep .5; ps -eo args | grep -c '^sleep 94'").stdout == "0\n"
box.delete()

# Everything at once: no answer may get lost, mixed up or left behind
box = sandboxd.Sandbox()


def mixed(i):
    match i % 6:
        case 0:
            assert box.run(f"echo {i}").stdout == f"{i}\n"
        case 1:
            assert box.python(f"print({i})").stdout == f"{i}\n"
        case 2:
            data = os.urandom(random.choice([0, 1, 70_000, 3_000_000]))
            box.write(f"f{i}", data)
            assert box.read(f"f{i}") == data
            box.run(f"rm f{i}")
        case 3:
            sock = []
            threading.Timer(random.random() / 5, lambda: sock and sock[0].shutdown(2)).start()
            try:
                box.run("sleep 3.3", on_connect=sock.append)
            except (OSError, http.client.HTTPException):
                pass
        case 4:
            assert box.run("sleep 40", timeout_s=1).exit_code is None
        case 5:
            try:
                box.read("nope")
                assert False
            except sandboxd.SandboxError as e:
                assert e.status == 400


def outlive(_):
    try:
        return box.run("sleep 30").exit_code
    except sandboxd.SandboxGone:
        return "gone"


with ThreadPoolExecutor(24) as pool:
    list(pool.map(mixed, range(360)))
    assert box.run("ps -eo args | grep -c '^sleep'; ls").stdout == "0\n"
    calls = [pool.submit(outlive, i) for i in range(12)]
    time.sleep(1)
    box.delete()
    assert {c.result(5) for c in calls} == {"gone"}

assert api("DELETE", sb)[0] == 204
assert sb.split("/")[-1] not in [s["id"] for s in api("GET", "/sandboxes")[1]]
print("all checks passed")
