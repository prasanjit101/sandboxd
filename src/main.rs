//! Runs AI agents' commands in gVisor sandboxes. README.md has the API.
mod usage;

use axum::{
    Extension, Json, Router,
    body::{Body, Bytes, HttpBody},
    extract::{DefaultBodyLimit, Path, Query, Request, State},
    http::{Method, StatusCode, header::AUTHORIZATION},
    middleware::{Next, from_fn, from_fn_with_state},
    response::Response,
    routing::{get, post, put},
};
use http_body::{Frame, SizeHint};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    collections::HashMap,
    env, fs, io,
    io::{Read, Write},
    net::{IpAddr, SocketAddr},
    os::unix::fs::PermissionsExt,
    pin::{Pin, pin},
    process::Stdio,
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, AtomicU64, Ordering::Relaxed},
    },
    task::{Context, Poll},
    time::{Duration, UNIX_EPOCH},
};
use tokio::{
    io::{AsyncBufReadExt, AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt, BufReader, copy_buf, split},
    net::{TcpListener, TcpStream, UnixListener, UnixStream, lookup_host},
    process::{Child, ChildStdin, ChildStdout, Command},
    signal::unix::{SignalKind, signal},
    sync::{OwnedMutexGuard, OwnedSemaphorePermit, Semaphore, mpsc, oneshot},
    task::JoinSet,
    time::{Instant, sleep, timeout},
    try_join,
};
use usage::{Counted, Usage};

const HOME: &str = "/opt/services/sandboxd";
const MAX_SANDBOXES: usize = 16; // unless SANDBOXD_MAX is set. The two ready ones included. Times DISK must fit on the disk
const MEMORY: u64 = 1 << 30; // per sandbox, gVisor's own included; sandboxd.service caps the total
const DISK: &str = "2g"; // per sandbox
const SAVES: u64 = 5 << 30; // of one user, compressed. With more than this, nothing new is saved
const SAVE_EVERY: Duration = Duration::from_secs(30); // while it is used, so that little is lost if it dies
const SAVE_LIMIT: Duration = Duration::from_secs(300); // less than TimeoutStopSec in sandboxd.service
const MAX_TAR: u64 = 3 << 30;
const MAX_FRAME: usize = 16 << 20; // MAX_FILE in agent.py
const MAX_COMMAND: usize = 1 << 20;
// What one user may ask of us, so that they can't use up what the others need. More is refused.
const CALLS: usize = 16; // at once, for each sandbox their key allows, and as many again
const BYTES: usize = 4 * MAX_FRAME; // of large requests and answers at once. This is our memory. Waits a while first
const RATE: f64 = 200.; // requests per second, twice as many for a moment

type Error = (StatusCode, String);
static STOPPING: AtomicBool = AtomicBool::new(false);

/// eprintln!() panics when the journal is gone, and fill() must not end.
macro_rules! log {
    ($($a:tt)*) => { drop(writeln!(io::stderr(), $($a)*)) };
}
type Answer = (Value, Vec<u8>);
/// The calls a sandbox is working on, by id. None once it can't answer any more.
type Calls = Arc<Mutex<Option<HashMap<u64, oneshot::Sender<Answer>>>>>;

struct Sandbox {
    id: String,
    child: Child, // `runsc run`, which lives as long as the sandbox
    to: tokio::sync::Mutex<ChildStdin>,
    calls: Calls,
    last_call: AtomicU64,
    still: tokio::sync::Mutex<()>,  // held while it is saved and can't answer
    allow: Arc<Mutex<Vec<String>>>, // domains, set when it is handed out
    traffic: Arc<[AtomicU64; 2]>,   // bytes sent and received
    _tasks: JoinSet<()>,               // proxy() and deliver(), end when dropped
    _slot: OwnedSemaphorePermit,
}

struct Entry {
    owner: String,
    save: Option<Save>, // if it has a name
    save_at: Mutex<Option<Instant>>, // None: nothing happened since the last one
    save_every: Mutex<Duration>,
    sandbox: Sandbox,
    ttl: Duration,
    expires: Mutex<Instant>,
    counted: Mutex<Counted>,
}

/// Whoever holds a key.
#[derive(Clone)]
struct User {
    name: String,
    max: usize,
    internet: String, // what `allow` may ask for: none, packages or any
    cpu_hours: f64,   // a month
    taken: Option<Arc<Taken>>,
}

/// What a user's requests take at the moment.
struct Share {
    calls: Arc<()>, // one more reference for each
    bytes: Arc<Semaphore>,
    recent: Mutex<(f64, Instant)>, // requests, going down by RATE each second
}

/// What one request takes. It is given back when all is gone that holds it: the request, work that goes on
/// after the client hung up, and the answer, which stays in memory until the client has read it.
struct Taken {
    _call: Arc<()>,
    _bytes: Option<OwnedSemaphorePermit>,
}

struct Answered(Body, #[allow(dead_code)] Arc<Taken>);

struct App {
    slots: Arc<Semaphore>,
    ready: tokio::sync::Mutex<mpsc::Receiver<Sandbox>>,
    usage: Mutex<Usage>, // locked after `sandboxes`
    sandboxes: Mutex<HashMap<String, Arc<Entry>>>, // in memory: only named ones outlive a restart, as saves
    starting: Mutex<Vec<String>>, // the users of sandboxes that are about to be in `sandboxes`
    locks: Mutex<HashMap<Save, Arc<tokio::sync::Mutex<()>>>>, // ponytail: never shrinks, some 200 bytes per name
    shares: Mutex<HashMap<String, Arc<Share>>>, // by user
}

/// Where the files of a named sandbox are kept.
#[derive(Clone, PartialEq, Eq, Hash)]
struct Save {
    dir: String,
    name: String,
}

impl Save {
    fn new(user: &User, name: &str) -> Result<Save, Error> {
        let fine = |s: &str| (1..=64).contains(&s.len()) && s.chars().all(|c| c.is_ascii_alphanumeric() || "-_".contains(c));
        if !fine(name) || !fine(&user.name) {
            return Err((StatusCode::BAD_REQUEST, "a name has 1 to 64 letters, digits, - or _".into()));
        }
        Ok(Save { dir: format!("{}/saved/{}", state_dir(), user.name), name: name.into() })
    }

    fn path(&self) -> String {
        format!("{}/{}.tar.zst", self.dir, self.name)
    }

    fn exists(&self) -> bool {
        fs::exists(self.path()).unwrap_or(false)
    }

    /// Name, size and time of all in `dir`.
    fn list(dir: &str) -> Vec<(String, u64, u64)> {
        let files = fs::read_dir(dir).into_iter().flatten().flatten();
        let mut all: Vec<_> = files
            .filter_map(|f| {
                let (name, meta) = (f.file_name().into_string().ok()?, f.metadata().ok()?);
                let time = meta.modified().ok()?.duration_since(UNIX_EPOCH).ok()?.as_secs();
                Some((name.strip_suffix(".tar.zst")?.into(), meta.len(), time))
            })
            .collect();
        all.sort();
        all
    }

    fn check_space(&self) -> Result<(), Error> {
        let others = Save::list(&self.dir).into_iter().filter(|(name, ..)| *name != self.name);
        match others.map(|(_, bytes, _)| bytes).sum::<u64>() {
            0..=SAVES => Ok(()),
            _ => Err((StatusCode::INSUFFICIENT_STORAGE, "your saves take too much space, delete some. copy_of still works".into())),
        }
    }
}

/// A line of .env. Read from there and not from our environment, which gVisor's processes inherit.
fn setting(name: &str) -> Option<String> {
    let file = fs::read_to_string(format!("{HOME}/.env")).unwrap_or_default();
    file.lines().find_map(|l| Some(l.strip_prefix(name)?.strip_prefix('=')?.trim().into()))
}

fn max_sandboxes() -> usize {
    setting("SANDBOXD_MAX").map_or(MAX_SANDBOXES, |n| n.parse().expect("SANDBOXD_MAX is a number"))
}

fn run_dir() -> String {
    env::var("RUNTIME_DIRECTORY").expect("RUNTIME_DIRECTORY, set by systemd")
}

/// systemd delegates the unit's cgroup to us and puts us in a child of it.
fn unit_cgroup() -> io::Result<String> {
    let own = fs::read_to_string("/proc/self/cgroup")?;
    Ok(own.trim().trim_start_matches("0::").rsplit_once('/').unwrap_or_default().0.into())
}

fn state_dir() -> String {
    env::var("STATE_DIRECTORY").expect("STATE_DIRECTORY, set by systemd")
}

fn runsc() -> Command {
    let mut c = Command::new(format!("{HOME}/gvisor/runsc"));
    c.args(["--root", &format!("{}/runsc", run_dir()), "--network=none", "--host-uds=open"]);
    c.arg(format!("--overlay2=root:dir={},size={DISK}", state_dir()));
    c.args(["--allow-rootfs-tar-annotation", "--tar-timestamp-resolution=nanoseconds"]);
    c
}

async fn runsc_ok(args: &[&str]) -> io::Result<()> {
    let o = runsc().args(args).output().await?;
    if o.status.success() { Ok(()) } else { Err(io::Error::other(format!("runsc {args:?}: {o:?}"))) }
}

/// The OCI description of one sandbox. With `restored`, its files come from file descriptor 9.
fn spec(id: &str, restored: bool) -> io::Result<Value> {
    let unit = unit_cgroup()?;
    Ok(json!({
        "ociVersion": "1.0.2",
        "process": {
            "user": {"uid": 1000, "gid": 1000},
            "args": ["tini", "--", "python3", "-Ic", include_str!("../agent.py")],
            "env": [
                "PATH=/home/user/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                "HOME=/home/user",
                "LANG=C.UTF-8",
                // agent.py forwards this port to proxy()
                "HTTPS_PROXY=http://127.0.0.1:3128",
                "https_proxy=http://127.0.0.1:3128",
                "HTTP_PROXY=http://127.0.0.1:3128",
                "http_proxy=http://127.0.0.1:3128",
                "NO_PROXY=localhost,127.0.0.1",
                "no_proxy=localhost,127.0.0.1",
                "NODE_USE_ENV_PROXY=1",
                // pip and npm -g install without root
                "PIP_BREAK_SYSTEM_PACKAGES=1",
                "NPM_CONFIG_PREFIX=/home/user/.local",
            ],
            "cwd": "/home/user",
            "noNewPrivileges": true,
        },
        "root": {"path": format!("{HOME}/rootfs")}, // writes go to runsc's overlay
        "hostname": "sandbox",
        "annotations": if restored { json!({"dev.gvisor.tar.rootfs.upper": "/proc/self/fd/9"}) } else { json!({}) },
        "mounts": [
            {"destination": "/proc", "type": "proc", "source": "proc"},
            {"destination": "/dev/shm", "type": "tmpfs", "source": "tmpfs", "options": ["nosuid", "nodev", "mode=1777"]},
            {"destination": "/run/proxy.sock", "type": "bind", "source": format!("{}/{id}/proxy.sock", run_dir()), "options": ["bind"]},
        ],
        "linux": {
            "cgroupsPath": format!("{unit}/{id}"),
            "namespaces": [{"type": "pid"}, {"type": "ipc"}, {"type": "uts"}, {"type": "mount"}, {"type": "network"}],
            "resources": {
                "memory": {"limit": MEMORY, "swap": MEMORY},
                "cpu": {"quota": 200_000, "period": 100_000}, // two processors, sandboxd.service caps the total
                "pids": {"limit": 1024},
            },
        },
    }))
}

impl Sandbox {
    async fn start(slot: OwnedSemaphorePermit, from_save: Option<&Save>) -> io::Result<Sandbox> {
        let mut random = [0; 16];
        fs::File::open("/dev/urandom")?.read_exact(&mut random)?;
        let id = format!("{:032x}", u128::from_ne_bytes(random));
        let dir = format!("{}/{id}", run_dir());
        fs::create_dir(&dir)?;
        fs::write(format!("{dir}/config.json"), spec(&id, from_save.is_some())?.to_string())?;
        let socket = format!("{dir}/proxy.sock");
        let listener = UnixListener::bind(&socket)?;
        fs::set_permissions(&socket, fs::Permissions::from_mode(0o666))?;
        let allow = Arc::new(Mutex::new(vec![]));
        let mut tasks = JoinSet::new();
        let traffic = Arc::<[AtomicU64; 2]>::default();
        tasks.spawn(proxy(listener, allow.clone(), traffic.clone()));
        let mut run = runsc();
        run.args(["run", "--bundle", &dir, &id]);
        if let Some(save) = from_save {
            // A save holds whatever untrusted code put there. It is never unpacked here, only inside gVisor.
            let mut bash = Command::new("bash");
            bash.args(["-c", r#"exec 9< <(zstd -dcq "$0" || kill -KILL $$); exec "$@""#, &save.path()]);
            bash.arg(run.as_std().get_program()).args(run.as_std().get_args());
            run = bash;
        }
        let mut child = run
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .kill_on_drop(true)
            .spawn()?;
        let to = child.stdin.take().unwrap().into();
        let mut from = BufReader::new(child.stdout.take().unwrap());
        let limit = if from_save.is_some() { 60 } else { 10 };
        let ready = timeout(Duration::from_secs(limit), receive(&mut from)).await;
        if !matches!(ready, Ok(Ok(_))) {
            destroy(&id).await;
            return Err(io::Error::other(format!("no answer from the agent: {ready:?}")));
        }
        // Files not yet written to disk count as memory, so a fast writer could be killed.
        // This slows it down first. With a wider gap, real memory hogs crawl for minutes.
        let high = format!("/sys/fs/cgroup{}/{id}/memory.high", unit_cgroup()?);
        fs::write(high, (MEMORY - (16 << 20)).to_string())?;
        let calls = Calls::new(Some(HashMap::new()).into());
        tasks.spawn(deliver(from, calls.clone()));
        Ok(Sandbox { id, child, to, calls, last_call: AtomicU64::new(0), still: ().into(), allow, traffic, _tasks: tasks, _slot: slot })
    }

    async fn send(&self, req: &Value, data: &[u8]) -> io::Result<()> {
        let mut to = self.to.lock().await;
        for f in [req.to_string().as_bytes(), data] {
            to.write_u32_le(f.len() as u32).await?;
            to.write_all(f).await?;
        }
        Ok(())
    }

    /// None if the sandbox died. `gone` ends when the client hangs up, that stops the command.
    async fn call(&self, mut req: Value, data: &[u8], gone: oneshot::Receiver<()>) -> Option<Answer> {
        let id = self.last_call.fetch_add(1, Relaxed) + 1;
        let (tx, mut answer) = oneshot::channel();
        self.calls.lock().unwrap().as_mut()?.insert(id, tx);
        req["id"] = id.into();
        self.send(&req, data).await.ok()?;
        tokio::select! {
            a = &mut answer => return a.ok(),
            _ = gone => self.send(&json!({"op": "stop", "id": id}), &[]).await.ok()?,
        }
        answer.await.ok()
    }

    /// Saves its files. It stands still meanwhile, so that they fit together, and stays so if it is
    /// the `last` time: whatever it did afterwards would be lost.
    async fn save(&self, to: &Save, last: bool) -> io::Result<()> {
        fs::create_dir_all(&to.dir)?;
        let (path, temporary) = (to.path(), format!("{}.tmp", to.path()));
        let _still = self.still.lock().await;
        let saved = async {
            runsc_ok(&["pause", &self.id]).await?;
            timeout(SAVE_LIMIT, self.write_files(&temporary)).await??;
            if !last {
                runsc_ok(&["resume", &self.id]).await?;
            }
            // Only a complete save may replace the last one.
            let from = temporary.clone();
            tokio::task::spawn_blocking(move || fs::File::open(&from)?.sync_all().and_then(|()| fs::rename(from, path))).await?
        }
        .await;
        if saved.is_err() {
            let _ = runsc_ok(&["resume", &self.id]).await;
            let _ = fs::remove_file(&temporary);
        }
        saved
    }

    async fn write_files(&self, path: &str) -> io::Result<()> {
        let mut tar = runsc().args(["tar", "rootfs-upper", &self.id]).stdout(Stdio::piped()).kill_on_drop(true).spawn()?;
        let mut zstd = Command::new("zstd").args(["-1qfo", path]).stdin(Stdio::piped()).kill_on_drop(true).spawn()?;
        let mut from = BufReader::with_capacity(1 << 20, tar.stdout.take().unwrap().take(MAX_TAR));
        let mut to = zstd.stdin.take().unwrap();
        let copied = tokio::select! {
            n = copy_buf(&mut from, &mut to) => n?,
            _ = self.memory_is_full() => MAX_TAR,
        };
        if copied == MAX_TAR {
            return Err(io::Error::other("it has too many or too large files"));
        }
        drop(to);
        // zstd is content with half a tar if the sandbox dies, so both have to succeed.
        let (tar, zstd) = (tar.wait().await?, zstd.wait().await?);
        if tar.success() && zstd.success() { Ok(()) } else { Err(io::Error::other(format!("runsc {tar}, zstd {zstd}"))) }
    }

    /// gVisor needs 1.7 KB of the sandbox's memory per file, and as much again to save it. It has to stop
    /// in time, or the kernel kills the sandbox. 100,000 files take 350 MB.
    async fn memory_is_full(&self) {
        let stat = format!("/sys/fs/cgroup{}/{}/memory.stat", unit_cgroup().unwrap_or_default(), self.id);
        let used = || -> Option<u64> { fs::read_to_string(&stat).ok()?.lines().next()?.strip_prefix("anon ")?.parse().ok() };
        // It may have much already and not need it, gVisor is slow to give memory back after files are deleted.
        let most = (used().unwrap_or(0) + (48 << 20)).clamp(MEMORY / 4 * 3, MEMORY / 6 * 5);
        while used().is_none_or(|n| n < most) {
            sleep(Duration::from_millis(50)).await;
        }
    }

    fn is_dead(&self) -> bool {
        self.calls.lock().unwrap().is_none()
    }

    fn is_busy(&self) -> bool {
        self.calls.lock().unwrap().as_ref().is_some_and(|c| !c.is_empty())
    }
}

/// Reads one message, written by untrusted code.
async fn receive(from: &mut BufReader<ChildStdout>) -> io::Result<Answer> {
    let mut frames = [vec![], vec![]];
    for f in &mut frames {
        let n = from.read_u32_le().await? as usize;
        if n > MAX_FRAME {
            return Err(io::Error::other("frame too large"));
        }
        f.resize(n, 0);
        from.read_exact(f).await?;
    }
    let [meta, data] = frames;
    Ok((serde_json::from_slice(&meta)?, data))
}

/// Hands answers to the calls waiting for them.
async fn deliver(mut from: BufReader<ChildStdout>, calls: Calls) {
    while let Ok(mut answer) = receive(&mut from).await {
        let id = answer.0.as_object_mut().and_then(|o| o.remove("id")?.as_u64());
        let call = id.and_then(|id| calls.lock().unwrap().as_mut()?.remove(&id));
        if let Some(call) = call {
            let _ = call.send(answer);
        }
    }
    calls.lock().unwrap().take(); // fails the waiting calls
}

async fn destroy(id: &str) {
    match runsc().args(["delete", "--force", id]).output().await {
        Ok(o) if o.status.success() => {}
        o => log!("deleting {id}: {o:?}"),
    }
    let _ = fs::remove_dir_all(format!("{}/{id}", run_dir()));
}

/// The only way out of a sandbox: HTTPS to the domains it was created with.
async fn proxy(listener: UnixListener, allow: Arc<Mutex<Vec<String>>>, traffic: Arc<[AtomicU64; 2]>) {
    let free = Arc::new(Semaphore::new(32)); // each connection takes two of our file descriptors
    let mut tunnels = JoinSet::new();
    loop {
        let permit = free.clone().acquire_owned().await.unwrap();
        while tunnels.try_join_next().is_some() {}
        match listener.accept().await {
            Ok((client, _)) => {
                let (allow, traffic) = (allow.lock().unwrap().clone(), traffic.clone());
                tunnels.spawn(async move {
                    let _ = tunnel(BufReader::new(client), &allow, &traffic).await;
                    drop(permit);
                });
            }
            Err(_) => sleep(Duration::from_secs(1)).await,
        }
    }
}

/// Answers one CONNECT request.
async fn tunnel(mut client: BufReader<UnixStream>, allow: &[String], [sent, received]: &[AtomicU64; 2]) -> io::Result<()> {
    let mut head = String::new();
    let mut lines = (&mut client).take(8192);
    while lines.read_line(&mut head).await? > 2 {}
    let target = head.strip_prefix("CONNECT ").and_then(|h| h.split(' ').next());
    let refused = match target.and_then(|t| t.strip_suffix(":443")) {
        None => "sandboxes only reach https:// addresses on port 443".into(),
        Some(_) if allow.is_empty() => "this sandbox was created without internet access".into(),
        Some(host) if !allowed(host, allow) => format!("{host} is not on this sandbox's allow list"),
        Some(host) => match timeout(Duration::from_secs(10), connect(host)).await {
            Ok(Ok(server)) => {
                client.write_all(b"HTTP/1.1 200 OK\r\n\r\n").await?;
                let ((from_client, to_client), (from_server, to_server)) = (split(client), split(server));
                try_join!(pass_on(from_client, to_server, sent), pass_on(from_server, to_client, received))?;
                return Ok(());
            }
            e => format!("connecting to {host} failed: {e:?}"),
        },
    };
    let head = format!("HTTP/1.1 403 {refused}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n", refused.len() + 1);
    client.write_all(format!("{head}{refused}\n").as_bytes()).await
}

/// Like copy(), but counts as it goes, as many connections never end properly.
async fn pass_on(mut from: impl AsyncRead + Unpin, mut to: impl AsyncWrite + Unpin, count: &AtomicU64) -> io::Result<()> {
    let mut buffer = vec![0; 32 << 10];
    loop {
        match from.read(&mut buffer).await? {
            0 => return to.shutdown().await,
            n => {
                count.fetch_add(n as u64, Relaxed);
                to.write_all(&buffer[..n]).await?;
            }
        }
    }
}

fn allowed(host: &str, allow: &[String]) -> bool {
    let host = host.to_ascii_lowercase();
    allow.iter().any(|a| match a.strip_prefix('*') {
        Some(end) => host.ends_with(end), // "*" alone allows everything
        None => host == *a,
    })
}

async fn connect(host: &str) -> io::Result<TcpStream> {
    // Never this machine or its private network, whatever the name resolves to.
    let addresses: Vec<SocketAddr> = lookup_host((host, 443)).await?.filter(|a| is_public(a.ip())).collect();
    TcpStream::connect(&addresses[..]).await
}

fn is_public(ip: IpAddr) -> bool {
    match ip.to_canonical() {
        IpAddr::V4(ip) => {
            let [a, b, ..] = ip.octets();
            let shared = a == 100 && (64..128).contains(&b);
            !(a == 0 || a >= 224 || shared || ip.is_loopback() || ip.is_private() || ip.is_link_local())
        }
        IpAddr::V6(ip) => ip.segments()[0] & 0xe000 == 0x2000 && ip.segments()[0] != 0x2002,
    }
}

/// Keeps two sandboxes ready: one in the channel, one waiting to get in.
async fn fill(slots: Arc<Semaphore>, ready: mpsc::Sender<Sandbox>) {
    loop {
        let slot = slots.clone().acquire_owned().await.unwrap();
        match Sandbox::start(slot, None).await {
            Ok(s) => ready.send(s).await.unwrap_or_default(),
            Err(e) => {
                log!("starting a sandbox: {e}");
                sleep(Duration::from_secs(1)).await;
            }
        }
    }
}

async fn tend(app: Arc<App>) {
    loop {
        sleep(Duration::from_secs(5)).await;
        let users: Vec<User> = users().into_iter().map(|(u, _)| u).collect();
        let used_up = |e: &Entry| users.iter().any(|u| u.name == e.owner && app.has_used_up(u));
        let all = app.sandboxes.lock().unwrap();
        for (id, stop) in all.iter().map(|(id, e)| (id, used_up(e))).filter(|(id, stop)| *stop || all[*id].is_over() || all[*id].has_to_save()) {
            let (app, id) = (app.clone(), id.clone());
            tokio::spawn(async move {
                if let Err((_, e)) = app.tend_one(&id, stop).await {
                    log!("{id}: {e}");
                }
            });
        }
    }
}

impl Entry {
    fn is_over(&self) -> bool {
        self.sandbox.is_dead() || !self.sandbox.is_busy() && *self.expires.lock().unwrap() < Instant::now()
    }

    fn has_to_save(&self) -> bool {
        self.save_at.lock().unwrap().is_some_and(|t| t < Instant::now())
    }

    fn touch(&self) {
        *self.expires.lock().unwrap() = Instant::now() + self.ttl;
        if self.save.is_some() {
            let every = *self.save_every.lock().unwrap();
            self.save_at.lock().unwrap().get_or_insert(Instant::now() + every);
        }
    }

    async fn save(&self, last: bool) -> Result<(), Error> {
        let Some(save) = &self.save else { return Ok(()) };
        self.save_at.lock().unwrap().take();
        let start = Instant::now();
        let saved = match save.check_space() {
            Ok(()) => self.sandbox.save(save, last).await.map_err(|e| (StatusCode::INSUFFICIENT_STORAGE, e.to_string())),
            Err(e) => Err(e),
        };
        // It stands still for at most a twentieth of the time.
        *self.save_every.lock().unwrap() =
            (if saved.is_ok() { SAVE_EVERY } else { 10 * SAVE_EVERY }).max(20 * start.elapsed());
        if saved.is_err() || self.sandbox.is_busy() {
            self.touch();
        }
        saved.map_err(|(status, e)| {
            log!("saving {}: {e}", save.path());
            (status, format!("could not save its files, it is still running: {e}"))
        })
    }
}

impl App {
    /// The only way to a sandbox, so that nobody gets at another user's.
    fn get(&self, user: &User, id: &str) -> Result<Arc<Entry>, Error> {
        let entry = self.sandboxes.lock().unwrap().get(id).filter(|e| e.owner == user.name).cloned();
        entry.ok_or((StatusCode::NOT_FOUND, "no such sandbox".into()))
    }

    /// Held while a name is started, saved or ended, so that these don't overlap.
    async fn lock(&self, save: &Save) -> OwnedMutexGuard<()> {
        let lock = self.locks.lock().unwrap().entry(save.clone()).or_default().clone();
        lock.lock_owned().await
    }

    fn running(&self, save: &Save) -> Option<(String, Arc<Entry>)> {
        let all = self.sandboxes.lock().unwrap();
        all.iter().find(|(_, e)| e.save.as_ref() == Some(save) && !e.sandbox.is_dead()).map(|(id, e)| (id.clone(), e.clone()))
    }

    async fn retire(&self, id: &str) {
        let entry = self.sandboxes.lock().unwrap().remove(id);
        if let Some(entry) = entry {
            self.count(&entry);
            destroy(id).await;
        }
    }

    /// Ends a sandbox. A named one is saved first, and goes on if that fails.
    async fn end(&self, id: &str, save: bool) -> Result<(), Error> {
        let Some(entry) = self.sandboxes.lock().unwrap().get(id).cloned() else { return Ok(()) };
        let saved = if save && !entry.sandbox.is_dead() { entry.save(true).await } else { Ok(()) };
        let died = entry.sandbox.is_dead();
        if saved.is_err() && !died {
            return saved;
        }
        self.retire(id).await;
        if died && (saved.is_err() || entry.save_at.lock().unwrap().is_some()) {
            return Err((StatusCode::GONE, "the sandbox had died, probably out of memory".into()));
        }
        Ok(())
    }

    async fn tend_one(&self, id: &str, stop: bool) -> Result<(), Error> {
        let Some(entry) = self.sandboxes.lock().unwrap().get(id).cloned() else { return Ok(()) };
        let _lock = match &entry.save {
            Some(s) => Some(self.lock(s).await),
            None => None,
        };
        if stop {
            // Saved if possible, but not going on if not, or that would be a way around the limit.
            let saved = self.end(id, true).await;
            return if saved.is_err() { self.end(id, false).await } else { Ok(()) };
        }
        // It may have been used or saved while this waited.
        if entry.is_over() {
            self.end(id, true).await
        } else if entry.has_to_save() {
            entry.save(false).await
        } else {
            Ok(())
        }
    }

    async fn ready(&self) -> Result<Sandbox, Error> {
        let next = async {
            let mut ready = self.ready.lock().await;
            loop {
                let mut s = ready.recv().await.expect("fill() never ends");
                if let Ok(None) = s.child.try_wait() {
                    return s;
                }
                destroy(&s.id).await;
            }
        };
        let busy = |_| (StatusCode::SERVICE_UNAVAILABLE, format!("no sandbox came free in 5 s, at most {} run at once", max_sandboxes()));
        timeout(Duration::from_secs(5), next).await.map_err(busy)
    }

    async fn restore(&self, save: &Save) -> Result<Sandbox, Error> {
        let slot = match self.slots.clone().try_acquire_owned() {
            Ok(slot) => slot,
            Err(_) => {
                let s = self.ready().await?; // for its place
                destroy(&s.id).await;
                s._slot
            }
        };
        let failed = |e| (StatusCode::INTERNAL_SERVER_ERROR, format!("could not start from the save: {e}"));
        Sandbox::start(slot, Some(save)).await.map_err(failed)
    }

    async fn create(&self, user: User, q: Create) -> Result<Value, Error> {
        if self.has_used_up(&user) {
            return Err((StatusCode::TOO_MANY_REQUESTS, format!("you have used your {} hours of processor time this month", user.cpu_hours)));
        }
        let allow = domains(&user, &q.allow)?;
        let save = q.name.map(|n| Save::new(&user, &n)).transpose()?;
        let source = q.copy_of.map(|n| Save::new(&user, &n)).transpose()?;
        if let Some(source) = &source {
            // ponytail: saves again for each copy, share one if many are made of a large project
            let _lock = self.lock(source).await;
            if let Some((_, entry)) = self.running(source) {
                entry.save(false).await?;
            }
            if !source.exists() {
                return Err((StatusCode::NOT_FOUND, format!("nothing is saved as {}", source.name)));
            }
        }
        let _lock = match &save {
            Some(s) => Some(self.lock(s).await),
            None => None,
        };
        if let Some(s) = &save {
            let running = self.running(s);
            if source.is_some() && (running.is_some() || s.exists()) {
                return Err((StatusCode::CONFLICT, format!("{} exists already", s.name)));
            }
            if let Some((id, entry)) = running {
                if *entry.sandbox.allow.lock().unwrap() != allow {
                    return Err((StatusCode::CONFLICT, format!("{} is running with another allow", s.name)));
                }
                entry.touch();
                return Ok(json!({"id": id, "files": "running"}));
            }
            s.check_space()?; // or it would go on without ever being saved
        }
        let from = source.or(save.clone().filter(Save::exists));
        let limit = {
            let (all, mut starting) = (self.sandboxes.lock().unwrap(), self.starting.lock().unwrap());
            let n = all.values().filter(|e| !e.sandbox.is_dead()).map(|e| &e.owner).chain(&*starting).filter(|o| **o == user.name).count();
            starting.push(user.name.clone());
            if n < user.max { Ok(()) } else { Err((StatusCode::TOO_MANY_REQUESTS, format!("you have {n} sandboxes, your key allows {}", user.max))) }
        };
        let sandbox = match (limit, &from) {
            (Err(e), _) => Err(e),
            (_, Some(s)) => self.restore(s).await,
            (_, None) => self.ready().await,
        };
        let mut all = self.sandboxes.lock().unwrap();
        let mut starting = self.starting.lock().unwrap();
        let one = starting.iter().position(|o| *o == user.name).expect("added above");
        starting.swap_remove(one);
        let sandbox = sandbox?;
        *sandbox.allow.lock().unwrap() = allow;
        let id = sandbox.id.clone();
        let ttl = Duration::from_secs(q.ttl_s.unwrap_or(900).clamp(1, 86_400));
        let expires = Instant::now().into();
        let entry = Entry { owner: user.name, save, save_at: None.into(), save_every: SAVE_EVERY.into(), sandbox, ttl, expires, counted: Counted::new().into() };
        entry.touch();
        self.usage.lock().unwrap().users.entry(entry.owner.clone()).or_default().sandboxes += 1;
        all.insert(id.clone(), entry.into());
        Ok(json!({"id": id, "files": if from.is_some() { "saved" } else { "new" }}))
    }

    async fn call(self: Arc<App>, user: User, id: String, req: Value, data: Bytes, seconds: u64) -> Result<Answer, Error> {
        let entry = self.get(&user, &id)?;
        // In its own task, because a client that hangs up cancels this one.
        let (_here, gone) = oneshot::channel();
        entry.touch();
        let task = tokio::spawn(async move {
            let _taken = user.taken;
            let mut call = pin!(entry.sandbox.call(req, &data, gone));
            let mut answer = timeout(Duration::from_secs(seconds + 5), &mut call).await;
            if answer.is_err() {
                drop(entry.sandbox.still.lock().await); // perhaps it couldn't answer because it was being saved
                answer = timeout(Duration::from_secs(5), &mut call).await;
            }
            entry.touch();
            if let Ok(Some(a)) = answer {
                return Ok(a);
            }
            self.retire(&id).await;
            Err((StatusCode::GONE, "the sandbox was deleted or died, probably out of memory".to_string()))
        });
        let (meta, data) = task.await.map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, e.to_string()))??;
        match meta["error"].as_str() {
            Some(e) => Err((StatusCode::BAD_REQUEST, e.into())),
            None => Ok((meta, data)),
        }
    }
}

#[derive(Deserialize)]
struct Create {
    ttl_s: Option<u64>,
    #[serde(default)]
    allow: String,
    name: Option<String>,
    copy_of: Option<String>,
}

fn domains(user: &User, allow: &str) -> Result<Vec<String>, Error> {
    let mut domains = vec![];
    for a in allow.split(',').map(str::trim).filter(|a| !a.is_empty()) {
        match a {
            _ if user.internet != "any" && (a != "packages" || user.internet != "packages") => {
                return Err((StatusCode::FORBIDDEN, format!("your key doesn't allow {a}")));
            }
            "packages" => domains.extend(include_str!("../packages.txt").lines().filter(|l| !l.starts_with('#')).map(String::from)),
            "*" => domains.push(a.into()),
            _ if a.trim_start_matches("*.").contains(|c: char| !c.is_ascii_alphanumeric() && !"-.".contains(c)) => {
                return Err((StatusCode::BAD_REQUEST, format!("not a domain name: {a}")));
            }
            _ => domains.push(a.to_ascii_lowercase()),
        }
    }
    Ok(domains)
}

/// Runs to its end even if the client hangs up, so that nothing is left half done.
async fn finish<T: Send + 'static>(work: impl Future<Output = Result<T, Error>> + Send + 'static) -> Result<T, Error> {
    tokio::spawn(work).await.map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, e.to_string()))?
}

async fn create(State(app): State<Arc<App>>, Extension(user): Extension<User>, Query(q): Query<Create>) -> Result<Json<Value>, Error> {
    finish(async move { app.create(user, q).await }).await.map(Json)
}

async fn saved(Extension(user): Extension<User>) -> Result<Json<Value>, Error> {
    let all = Save::list(&Save::new(&user, "any")?.dir);
    Ok(Json(all.iter().map(|(name, bytes, time)| json!({"name": name, "bytes": bytes, "time": time})).collect()))
}

/// Deletes a save, and the running sandbox of that name without saving it.
async fn forget(State(app): State<Arc<App>>, Extension(user): Extension<User>, Path(name): Path<String>) -> Result<StatusCode, Error> {
    finish(async move {
        let save = Save::new(&user, &name)?;
        let _lock = app.lock(&save).await;
        let running = app.running(&save);
        if let Some((id, _)) = &running {
            app.retire(id).await;
        }
        if fs::remove_file(save.path()).is_err() && running.is_none() {
            return Err((StatusCode::NOT_FOUND, format!("nothing is saved as {name}")));
        }
        Ok(StatusCode::NO_CONTENT)
    })
    .await
}

async fn list(State(app): State<Arc<App>>, Extension(user): Extension<User>) -> Json<Value> {
    let all = app.sandboxes.lock().unwrap();
    let left = |e: &Entry| e.expires.lock().unwrap().saturating_duration_since(Instant::now()).as_secs();
    let own = all.iter().filter(|(_, e)| e.owner == user.name);
    Json(own.map(|(id, e)| json!({"id": id, "expires_in_s": left(e), "name": e.save.as_ref().map(|s| &s.name)})).collect())
}

#[derive(Deserialize)]
struct Delete {
    save: Option<String>,
}

async fn delete(
    State(app): State<Arc<App>>,
    Extension(user): Extension<User>,
    Path(id): Path<String>,
    Query(q): Query<Delete>,
) -> Result<StatusCode, Error> {
    finish(async move {
        let entry = app.get(&user, &id)?;
        let _lock = match &entry.save {
            Some(s) => Some(app.lock(s).await),
            None => None,
        };
        app.end(&id, q.save.as_deref() != Some("no")).await?; // a running command fails, its call answers 410
        Ok(StatusCode::NO_CONTENT)
    })
    .await
}

#[derive(Deserialize)]
struct Exec {
    cmd: Option<String>,
    python: Option<String>,
    timeout_s: Option<u64>,
    #[serde(default)]
    cwd: String,
    #[serde(default)]
    env: HashMap<String, String>,
}

async fn exec(State(app): State<Arc<App>>, Extension(user): Extension<User>, Path(id): Path<String>, Json(e): Json<Exec>) -> Result<Json<Value>, Error> {
    if e.cmd.is_some() == e.python.is_some() {
        return Err((StatusCode::BAD_REQUEST, "send either cmd or python".into()));
    }
    let seconds = e.timeout_s.unwrap_or(60).clamp(1, 3600);
    let req = json!({"op": "run", "cmd": e.cmd, "python": e.python, "timeout_s": seconds, "cwd": e.cwd, "env": e.env});
    Ok(Json(app.call(user, id, req, Bytes::new(), seconds).await?.0))
}

#[derive(Deserialize)]
struct File {
    path: String,
}

async fn read(State(app): State<Arc<App>>, Extension(user): Extension<User>, Path(id): Path<String>, Query(f): Query<File>) -> Result<Vec<u8>, Error> {
    Ok(app.call(user, id, json!({"op": "read", "path": f.path}), Bytes::new(), 10).await?.1)
}

async fn write(State(app): State<Arc<App>>, Extension(user): Extension<User>, Path(id): Path<String>, Query(f): Query<File>, body: Bytes) -> Result<StatusCode, Error> {
    app.call(user, id, json!({"op": "write", "path": f.path}), body, 10).await?;
    Ok(StatusCode::NO_CONTENT)
}

/// All users and their keys. Ours is in .env, other people's are in `users`. That is read every time, so
/// changes count at once.
fn users() -> Vec<(User, String)> {
    let own = format!("main {} any inf {}", max_sandboxes(), setting("SANDBOXD_TOKEN").unwrap_or_default());
    let others = fs::read_to_string(format!("{HOME}/users")).unwrap_or_default();
    let user = |line: &str| {
        let [name, max, internet, cpu_hours, key] = line.split_whitespace().collect::<Vec<_>>()[..] else { return None };
        let (max, cpu_hours) = (max.parse().unwrap_or(0), cpu_hours.parse().unwrap_or(0.));
        let user = User { name: name.into(), max, internet: internet.into(), cpu_hours, taken: None };
        (key.len() >= 32 && !line.starts_with('#')).then(|| (user, key.into()))
    };
    others.lines().chain([&*own]).filter_map(user).collect()
}

fn find_user(token: &[u8]) -> Option<User> {
    // Compares everything, so timing says nothing about the key.
    let same = |key: &str| token.iter().zip(key.as_bytes()).fold(token.len() ^ key.len(), |d, (a, b)| d | (a ^ b) as usize) == 0;
    users().into_iter().fold(None, |found, (user, key)| if same(&key) { Some(user) } else { found })
}

async fn auth(mut req: Request, next: Next) -> Result<Response, Error> {
    if STOPPING.load(Relaxed) {
        return Err((StatusCode::SERVICE_UNAVAILABLE, "sandboxd is stopping".into())); // this could not be saved any more
    }
    let given = req.headers().get(AUTHORIZATION).and_then(|h| h.as_bytes().strip_prefix(b"Bearer "));
    let user = given.and_then(find_user).ok_or((StatusCode::UNAUTHORIZED, "wrong or missing token".into()))?;
    req.extensions_mut().insert(user);
    Ok(next.run(req).await)
}

impl Default for Share {
    fn default() -> Share {
        Share { calls: Default::default(), bytes: Semaphore::new(BYTES).into(), recent: (0., Instant::now()).into() }
    }
}

impl Share {
    async fn take(&self, most: usize, bytes: usize) -> Result<Taken, &'static str> {
        {
            let mut recent = self.recent.lock().unwrap();
            let n = (recent.0 - RATE * recent.1.elapsed().as_secs_f64()).max(0.);
            *recent = (n, Instant::now());
            if n >= 2. * RATE {
                return Err("too many requests per second");
            }
            recent.0 += 1.;
        }
        let _call = self.calls.clone();
        if Arc::strong_count(&_call) - 1 > most {
            return Err("too many requests at once");
        }
        // Small ones don't wait behind large ones. `most` is enough for them.
        let _bytes = match bytes {
            0..=0xffff => None,
            _ => {
                let free = self.bytes.clone().acquire_many_owned(bytes.min(BYTES) as u32);
                Some(timeout(Duration::from_secs(10), free).await.map_err(|_| "too many large files at once")?.unwrap())
            }
        };
        Ok(Taken { _call, _bytes })
    }
}

impl HttpBody for Answered {
    type Data = Bytes;
    type Error = axum::Error;

    fn poll_frame(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Result<Frame<Bytes>, axum::Error>>> {
        Pin::new(&mut self.0).poll_frame(cx)
    }

    // is_end_stream() stays false: then hyper keeps this until all is sent, and not only until it has read it.

    fn size_hint(&self) -> SizeHint {
        self.0.size_hint()
    }
}

/// Comes after auth().
async fn limit(State(app): State<Arc<App>>, Extension(mut user): Extension<User>, mut req: Request, next: Next) -> Result<Response, Error> {
    let share = app.shares.lock().unwrap().entry(user.name.clone()).or_default().clone();
    let body = req.body().size_hint().upper().map_or(MAX_FRAME, |n| n.min(MAX_FRAME as u64) as usize);
    let bytes = match req.uri().path() {
        path if path.ends_with("/exec") => 16 * body, // JSON takes much more memory than it is long
        path if path.ends_with("/files") && req.method() != Method::PUT => MAX_FRAME, // its size isn't known yet
        _ => body,
    };
    let taken = share.take(CALLS.saturating_mul(user.max.saturating_add(1)), bytes).await;
    let taken = Arc::new(taken.map_err(|e| (StatusCode::TOO_MANY_REQUESTS, e.to_string()))?);
    user.taken = Some(taken.clone());
    req.extensions_mut().insert(user);
    Ok(next.run(req).await.map(|body| Body::new(Answered(body, taken))))
}

/// systemd sends SIGTERM only to us, and waits for this before it kills the sandboxes.
async fn save_all_at_the_end(app: Arc<App>) {
    signal(SignalKind::terminate()).expect("a signal handler").recv().await;
    STOPPING.store(true, Relaxed);
    let all: Vec<_> = app.sandboxes.lock().unwrap().iter().map(|(id, e)| (id.clone(), e.save.clone())).collect();
    let mut saving = JoinSet::new();
    for (id, save) in all {
        let app = app.clone();
        saving.spawn(async move {
            if let Some(s) = save {
                let _lock = app.lock(&s).await;
                let _ = app.end(&id, true).await; // it logs what fails
            }
        });
    }
    saving.join_all().await;
    if let Err(e) = app.measure() {
        log!("writing the usage: {e}");
    }
    std::process::exit(0);
}

async fn measure(app: Arc<App>) {
    loop {
        sleep(Duration::from_secs(60)).await;
        if let Err(e) = app.measure() {
            log!("writing the usage: {e}");
        }
    }
}

#[derive(Deserialize)]
struct Month {
    month: Option<String>,
}

/// Everybody sees their own. Our own key, the one from .env, sees all.
async fn usage(State(app): State<Arc<App>>, Extension(user): Extension<User>, Query(q): Query<Month>) -> Result<Json<Value>, Error> {
    app.measure().map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, e.to_string()))?;
    let month = q.month.unwrap_or_else(|| usage::today()[..7].into());
    let only = (user.name != "main").then_some(&*user.name);
    Ok(Json(json!(usage::report(&month, only))))
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> io::Result<()> {
    assert!(setting("SANDBOXD_TOKEN").is_some_and(|t| t.len() >= 32), "SANDBOXD_TOKEN needs at least 32 characters");
    let (tx, rx) = mpsc::channel(1);
    for file in fs::read_dir(format!("{}/saved", state_dir())).into_iter().flatten().flatten().flat_map(|d| fs::read_dir(d.path())).flatten().flatten() {
        if file.path().extension().is_some_and(|e| e == "tmp") {
            fs::remove_file(file.path())?; // a save that was cut short
        }
    }
    let slots = Arc::new(Semaphore::new(max_sandboxes()));
    let app = Arc::new(App { usage: Usage::load()?.into(), slots: slots.clone(), ready: rx.into(), sandboxes: Default::default(), starting: Default::default(), locks: Default::default(), shares: Default::default() });
    tokio::spawn(fill(slots, tx));
    tokio::spawn(tend(app.clone()));
    tokio::spawn(measure(app.clone()));
    tokio::spawn(save_all_at_the_end(app.clone()));
    let router = Router::new()
        .route("/sandboxes", post(create).get(list))
        .route("/sandboxes/{id}", axum::routing::delete(delete))
        .route("/sandboxes/{id}/exec", post(exec).layer(DefaultBodyLimit::max(MAX_COMMAND)))
        .route("/sandboxes/{id}/files", get(read).merge(put(write)))
        .route("/usage", get(usage))
        .route("/saved", get(saved))
        .route("/saved/{name}", axum::routing::delete(forget))
        .layer(DefaultBodyLimit::max(MAX_FRAME))
        .layer(from_fn_with_state(app.clone(), limit))
        .layer(from_fn(auth))
        .with_state(app);
    axum::serve(TcpListener::bind("127.0.0.1:8030").await?, router).await
}
