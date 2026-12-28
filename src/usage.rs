//! What each user used, day by day. Kept in usage/<day>.json and written every minute.
use crate::{App, Entry, Save, Sandbox, User, state_dir, unit_cgroup};
use serde::{Deserialize, Serialize};
use std::{collections::BTreeMap, fs, io, process::Command, sync::atomic::Ordering::Relaxed, time::Instant};

#[derive(Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct Totals {
    pub sandboxes: u64,
    sandbox_seconds: f64,
    cpu_seconds: f64,
    sent_bytes: u64,
    received_bytes: u64,
    saved_gb_hours: f64,
}

type Users = BTreeMap<String, Totals>;

pub struct Usage {
    day: String,
    pub users: Users,
    before: BTreeMap<String, f64>, // seconds of processor time this month, without today
    saves_counted: Instant,
}

/// What a sandbox had used when it was last counted.
pub struct Counted {
    at: Instant,
    cpu: u64,
    traffic: [u64; 2],
}

impl Counted {
    pub fn new() -> Counted {
        Counted { at: Instant::now(), cpu: 0, traffic: [0; 2] }
    }
}

pub fn today() -> String {
    let date = Command::new("date").args(["-u", "+%F"]).output().expect("date runs");
    String::from_utf8_lossy(&date.stdout).trim().into()
}

fn path(day: &str) -> String {
    format!("{}/usage/{day}.json", state_dir())
}

fn read(day: &str) -> Users {
    fs::read(path(day)).ok().and_then(|f| serde_json::from_slice(&f).ok()).unwrap_or_default()
}

impl Usage {
    pub fn load() -> io::Result<Usage> {
        fs::create_dir_all(format!("{}/usage", state_dir()))?;
        let day = today();
        let seconds = |days: Users| days.iter().filter(|(d, _)| **d != day).map(|(_, t)| t.cpu_seconds).sum();
        let before = report(&day[..7], None).into_iter().map(|(user, days)| (user, seconds(days))).collect();
        Ok(Usage { users: read(&day), before, day, saves_counted: Instant::now() })
    }

    fn write(&self) -> io::Result<()> {
        let temporary = format!("{}/usage/new", state_dir());
        fs::write(&temporary, serde_json::to_string_pretty(&self.users)?)?;
        fs::rename(temporary, path(&self.day))
    }
}

/// Microseconds of processor time. None once it is gone.
fn cpu(s: &Sandbox) -> Option<u64> {
    let stat = fs::read_to_string(format!("/sys/fs/cgroup{}/{}/cpu.stat", unit_cgroup().ok()?, s.id)).ok()?;
    stat.lines().next()?.strip_prefix("usage_usec ")?.parse().ok()
}

impl App {
    /// Adds what a sandbox used since the last time.
    pub fn count(&self, e: &Entry) {
        let mut last = e.counted.lock().unwrap();
        let now = Counted {
            at: Instant::now(),
            cpu: cpu(&e.sandbox).unwrap_or(last.cpu),
            traffic: [0, 1].map(|i| e.sandbox.traffic[i].load(Relaxed)),
        };
        let mut usage = self.usage.lock().unwrap();
        let t = usage.users.entry(e.owner.clone()).or_default();
        t.sandbox_seconds += (now.at - last.at).as_secs_f64();
        t.cpu_seconds += (now.cpu - last.cpu) as f64 / 1e6;
        t.sent_bytes += now.traffic[0] - last.traffic[0];
        t.received_bytes += now.traffic[1] - last.traffic[1];
        *last = now;
    }

    /// Counts everything up to now and writes it down.
    pub fn measure(&self) -> io::Result<()> {
        for e in self.sandboxes.lock().unwrap().values() {
            self.count(e);
        }
        let mut usage = self.usage.lock().unwrap();
        let hours = usage.saves_counted.elapsed().as_secs_f64() / 3600.;
        usage.saves_counted = Instant::now();
        for user in fs::read_dir(format!("{}/saved", state_dir())).into_iter().flatten().flatten() {
            let bytes: u64 = Save::list(&user.path().to_string_lossy()).iter().map(|(_, bytes, _)| bytes).sum();
            if bytes > 0 {
                let t = usage.users.entry(user.file_name().to_string_lossy().into()).or_default();
                t.saved_gb_hours += bytes as f64 / (1 << 30) as f64 * hours;
            }
        }
        usage.write()?;
        if today() != usage.day {
            *usage = Usage::load()?;
        }
        Ok(())
    }

    /// Up to a minute late.
    pub fn has_used_up(&self, user: &User) -> bool {
        let usage = self.usage.lock().unwrap();
        let today = usage.users.get(&user.name).map_or(0., |t| t.cpu_seconds);
        usage.before.get(&user.name).unwrap_or(&0.) + today >= user.cpu_hours * 3600.
    }
}

/// By user, then by day. `only` for one user.
pub fn report(month: &str, only: Option<&str>) -> BTreeMap<String, Users> {
    let mut all: BTreeMap<String, Users> = BTreeMap::new();
    for file in fs::read_dir(format!("{}/usage", state_dir())).into_iter().flatten().flatten() {
        let file = file.file_name().to_string_lossy().into_owned();
        let Some(day) = file.strip_suffix(".json").filter(|d| d.starts_with(month)) else { continue };
        for (user, totals) in read(day) {
            if only.is_none_or(|o| o == user) {
                all.entry(user).or_default().insert(day.into(), totals);
            }
        }
    }
    all
}
