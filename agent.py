"""The helper inside each sandbox. sandboxd talks to it over stdin/stdout.

A message is two frames, JSON then raw bytes. A frame is a u32 length and its bytes.
Answers carry the id of their request and come in any order.
"""
import contextlib, json, multiprocessing, os, select, shutil, signal, site, struct, subprocess, sys, tempfile, time, traceback

MAX_OUTPUT = 1 << 20  # per stream; the end is kept, that's where errors are
MAX_FILE = 16 << 20  # MAX_FRAME in main.rs
HOME = "/home/user"

stdout = sys.stdout.buffer
tempfile.tempdir = "/tmp"  # don't try others when the disk is full, creating a file there still works
fork = multiprocessing.get_context("fork")
os.dup2(os.open(os.devnull, os.O_RDWR), 2)  # or commands could write to the host's journal
signal.signal(signal.SIGTERM, lambda *_: None)  # survive an agent's `pkill python3`


def run_python(req, out, err):
    os.setsid()
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    os.dup2(2, 0)
    os.dup2(out.fileno(), 1)
    os.dup2(err.fileno(), 2)
    os.chdir(os.path.join(HOME, req["cwd"]))
    os.environ.update(req["env"])
    sys.path.insert(0, "")
    site.addsitedir(site.getusersitepackages())  # what pip installed
    sys.argv = [""]
    try:
        exec(compile(req["python"], "<python>", "exec"), {"__name__": "__main__"})
    except Exception as e:
        traceback.print_exception(e.with_traceback(e.__traceback__.tb_next))
        sys.exit(1)


def tail(f):
    size = f.seek(0, 2)
    f.seek(max(0, size - MAX_OUTPUT))
    return f.read(MAX_OUTPUT).decode(errors="replace"), size > MAX_OUTPUT


class Job:
    """A running command."""

    def __init__(self, req):
        self.id = req["id"]
        self.deadline = time.monotonic() + req["timeout_s"]
        # Files, not pipes: a background process would hold a pipe open forever.
        self.out, self.err = tempfile.TemporaryFile(), tempfile.TemporaryFile()
        if req["python"] is not None:  # forks this warm interpreter, saves its startup
            self.process = fork.Process(target=run_python, args=(req, self.out, self.err))
            self.process.start()
        else:
            self.process = subprocess.Popen(
                ["bash", "-c", req["cmd"]], stdin=subprocess.DEVNULL, stdout=self.out, stderr=self.err,
                start_new_session=True, cwd=os.path.join(HOME, req["cwd"]), env={**os.environ, **req["env"]})

    def finish(self, stop):
        p = self.process
        if stop:
            p.kill()  # it may not have its own session yet
            with contextlib.suppress(ProcessLookupError):
                os.killpg(p.pid, signal.SIGKILL)
        code = p.wait() if isinstance(p, subprocess.Popen) else p.join() or p.exitcode
        # The rest of the session: `timeout` makes its own process group. Again until nothing is
        # found, because pkill misses what starts while it looks.
        while stop and subprocess.run(["pkill", "-KILL", "-s", str(p.pid)]).returncode == 0:
            pass
        with self.out, self.err:
            (out, cut1), (err, cut2) = tail(self.out), tail(self.err)
        if shutil.disk_usage("/tmp").free < 1 << 20:  # then the output is incomplete too
            err += "\n[sandbox] the disk is full\n"
        reply(self.id, {"exit_code": None if stop else code, "stdout": out, "stderr": err, "truncated": cut1 or cut2})


def write(req, data):
    path = os.path.join(HOME, req["path"])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return {}, b""


def read(req, _):
    with open(os.path.join(HOME, req["path"]), "rb") as f:
        data = f.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise ValueError(f"file is larger than {MAX_FILE} bytes")
    return {}, data


def read_exactly(n):
    data = bytearray()
    while len(data) < n:
        chunk = os.read(0, n - len(data))  # unbuffered, or select() below could miss a message
        if not chunk:
            sys.exit()
        data += chunk
    return data


def receive():
    return read_exactly(struct.unpack("<I", read_exactly(4))[0])


def reply(id, meta, data=b""):
    for frame in json.dumps({"id": id, **meta}).encode(), data:
        stdout.write(struct.pack("<I", len(frame)) + frame)
    stdout.flush()


def handle(req, data):
    if req["op"] == "run":
        job = Job(req)
        jobs[os.pidfd_open(job.process.pid)] = job  # readable once it exits
    elif req["op"] == "stop":
        for job in jobs.values():
            if job.id == req["id"]:
                job.deadline = 0
    else:
        reply(req["id"], *{"write": write, "read": read}[req["op"]](req, data))


# HTTPS_PROXY points here, the socket leads to proxy() in main.rs
subprocess.Popen(["socat", "-t60", "TCP-LISTEN:3128,bind=127.0.0.1,fork,reuseaddr", "UNIX-CONNECT:/run/proxy.sock"],
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
subprocess.run(["bash", "-c", ":"])  # loads it, so the first command is as fast as the rest
reply(0, {})  # ready
jobs = {}
while True:
    wait = min((j.deadline for j in jobs.values()), default=None)
    ready = select.select([0, *jobs], [], [], wait and max(0, wait - time.monotonic()))[0]
    for fd, job in list(jobs.items()):
        if fd in ready or job.deadline <= time.monotonic():
            del jobs[fd]
            os.close(fd)
            job.finish(stop=fd not in ready)
    if 0 in ready:
        req, data = json.loads(receive()), receive()
        try:
            handle(req, data)
        except Exception as e:
            reply(req["id"], {"error": f"{type(e).__name__}: {e}"})
