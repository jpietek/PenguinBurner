//! Temporary AMD scan offsets are leased to the authenticated socket peer. The
//! PID comes from SO_PEERCRED and the pidfd remains tied to that same process.
use crate::amd_recovery::{self, Record};
use std::collections::BTreeMap;
use std::fs::File;
use std::os::fd::{AsFd, AsRawFd, OwnedFd};
use std::os::unix::fs::MetadataExt;
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use anyhow::{anyhow, bail, ensure, Context, Result};
use nix::poll::{poll, PollFd, PollFlags, PollTimeout};
use nix::sys::socket::{
    getsockopt,
    sockopt::{PeerCredentials, PeerPidfd},
};
use serde::Deserialize;
use serde_json::{json, Value};

use crate::gpu::amdgpu::{self, ControlChanged, PendingPowerCap, ScanSettings, DRIVER};

use crate::gpu::amdgpu::boundaries::{self, State as BoundaryState};
use crate::gpu::amdgpu::references::{References, Trial, MAX_STEPS};

#[derive(serde::Serialize, serde::Deserialize, Clone)]
struct Scalar {
    original: ScanSettings,
    owned: ScanSettings,
    prior_to_failed_commit: Option<ScanSettings>,
    pending_cap: Option<PendingPowerCap>,
}

struct Lease {
    scalar: Scalar,
    record: Arc<Record>,
    boundaries: Option<boundaries::Trial>,
    references: Option<Trial>,
    pid: i32,
    fd: OwnedFd,
    device_dir: File,
    cleanup_attempts: u32,
    next_cleanup: Option<Instant>,
}

impl Lease {
    fn new(
        stream: &UnixStream,
        pid: i32,
        device: &Path,
        device_dir: File,
        original: ScanSettings,
        mut references: Option<Trial>,
    ) -> Result<Self> {
        let fd = getsockopt(stream, PeerPidfd)
            .context("could not bind scan to socket peer lifetime (requires Linux 6.5+)")?;
        let driver = device.parent().context("missing AMD driver directory")?;
        let bdf = device
            .file_name()
            .and_then(|v| v.to_str())
            .context("missing PCI bus ID")?;
        let record = Record::lock(&amd_recovery::directory(driver), bdf, &device_dir)?;
        record.require_clear()?;
        if let Some(trial) = &mut references {
            trial.record = Some(record.clone());
        }
        Ok(Self {
            scalar: Scalar {
                original,
                owned: original,
                prior_to_failed_commit: None,
                pending_cap: None,
            },
            record,
            boundaries: None,
            fd,
            pid,
            device_dir,
            references,
            cleanup_attempts: 0,
            next_cleanup: None,
        })
    }

    fn target(&self) -> PathBuf {
        PathBuf::from(format!("/proc/self/fd/{}", self.device_dir.as_raw_fd()))
    }

    fn alive(&self) -> bool {
        let mut fd = [PollFd::new(self.fd.as_fd(), PollFlags::POLLIN)];
        loop {
            match poll(&mut fd, PollTimeout::ZERO) {
                Err(nix::errno::Errno::EINTR) => continue,
                result => return matches!(result, Ok(0)),
            }
        }
    }
}

struct Leases {
    active: BTreeMap<PathBuf, Lease>,
    shutting_down: bool,
    monitor_running: bool,
}

static LEASES: Mutex<Leases> = Mutex::new(Leases {
    active: BTreeMap::new(),
    shutting_down: false,
    monitor_running: false,
});

fn lact_active() -> bool {
    // Connecting a UNIX socket is read-only and distinguishes a running daemon from a stale inode.
    UnixStream::connect("/run/lactd.sock").is_ok()
}

pub fn status() -> Result<Value, String> {
    let lact = lact_active();
    let mut cards = amdgpu::cards(Path::new(DRIVER), lact).map_err(|e| e.to_string())?;
    if cards
        .iter()
        .any(|c| c.can_set_offset || c.can_test_references || c.boundaries.can_test_boundaries)
    {
        let (test_socket, _peer) = UnixStream::pair().map_err(|e| e.to_string())?;
        if getsockopt(&test_socket, PeerPidfd).is_err() {
            for card in &mut cards {
                if card.boundaries.can_test_boundaries {
                    card.boundaries.can_test_boundaries = false;
                    card.boundaries.boundary_reason=Some("Temporary boundary trials require kernel socket peer pidfd support (Linux 6.5+).".into());
                }
                if card.can_test_references {
                    card.can_test_references = false;
                    card.can_test_reference_clocks = false;
                    card.reference_reason = Some("Temporary firmware trials require kernel socket peer pidfd support (Linux 6.5+).".into());
                }
                if !card.can_set_offset {
                    continue;
                }
                card.can_set_offset = false;
                card.reason =
                    Some("Temporary scans require kernel socket peer pidfd support (Linux 6.5+).");
            }
        }
    }
    Ok(json!({"cards": cards, "lact_active":lact}))
}

#[derive(Deserialize)]
#[serde(tag = "method", deny_unknown_fields)]
enum Request {
    #[serde(rename = "amd_set_offset")]
    Set {
        pci_bus_id: String,
        offset_mv: i32,
        expected_offset_mv: i32,
        target_sclk_offset_mhz: Option<i32>,
        expected_sclk_offset_mhz: Option<i32>,
        target_sclk_max_mhz: Option<i32>,
        expected_sclk_max_mhz: Option<i32>,
        target_mclk_max_mhz: Option<i32>,
        expected_mclk_max_mhz: Option<i32>,
        temporary: bool,
    },
    #[serde(rename = "amd_set_boundaries")]
    SetBoundaries {
        pci_bus_id: String,
        expected_offsets_mv: boundaries::Offsets,
        offsets_mv: boundaries::Offsets,
        expected_core_mhz: Option<i32>,
        target_core_mhz: Option<i32>,
        temporary: bool,
    },
    #[serde(rename = "amd_set_references")]
    SetReferences {
        pci_bus_id: String,
        expected_references_q2: References,
        steps_down: [u8; 5],
        expected_sclk_max_mhz: Option<i32>,
        target_sclk_max_mhz: Option<i32>,
        // A global undervolt held under the trials, as in a chained Auto UV run.
        expected_offset_mv: Option<i32>,
        target_offset_mv: Option<i32>,
        temporary: bool,
    },
    #[serde(rename = "amd_release_offset")]
    Release { pci_bus_id: String },
}

fn device_path(driver: &Path, bdf: &str) -> Result<PathBuf> {
    ensure!(amdgpu::valid_bdf(bdf), "invalid full PCI bus ID");
    let device = driver.join(bdf.to_ascii_lowercase());
    ensure!(
        std::fs::read_to_string(device.join("vendor")).is_ok_and(|v| v.trim() == "0x1002"),
        "AMD GPU {bdf} is not bound to amdgpu"
    );
    Ok(device)
}

type WriteOffset = fn(&Path, ScanSettings, &mut Option<PendingPowerCap>, bool) -> Result<()>;

fn restore(lease: &mut Lease, lact: bool, write: WriteOffset) -> Result<()> {
    let device = lease.target();
    if let Some(trial) = lease.boundaries.as_mut() {
        return trial.restore(&device, lact);
    }
    if let Some(trial) = lease.references.as_mut() {
        return trial.restore(&device, lact);
    }
    restore_scalar(&mut lease.scalar, &device, &lease.record, lact, write)
}

fn restore_scalar(
    state: &mut Scalar,
    device: &Path,
    record: &Record,
    lact: bool,
    write: WriteOffset,
) -> Result<()> {
    let table = amdgpu::read_table(device)?;
    let current = state.original.read_owned(&table)?;
    if current == state.original
        && state.prior_to_failed_commit.is_none()
        && state.pending_cap.is_none()
    {
        return Ok(());
    }
    // A staged command or failed commit can expose a mix of old/new fields.
    // Refuse rollback if either field moved independently outside this state.
    let mut known = [
        Some(state.original),
        Some(state.owned),
        state.prior_to_failed_commit,
    ]
    .into_iter()
    .flatten();
    let is_ours = if state.prior_to_failed_commit.is_some() {
        known.clone().any(|v| v.offset_mv == current.offset_mv)
            && known
                .clone()
                .any(|v| v.sclk_max_mhz == current.sclk_max_mhz)
            && known
                .clone()
                .any(|v| v.sclk_offset_mhz == current.sclk_offset_mhz)
            && known.any(|v| v.mclk_max_mhz == current.mclk_max_mhz)
    } else {
        current == state.original || current == state.owned
    };
    if !is_ours {
        return Err(ControlChanged(
            "AMD scan settings changed externally; leaving the current values intact",
        )
        .into());
    }
    if lact {
        return Err(ControlChanged("LACT took control; leaving its settings intact").into());
    }
    if current == state.original && state.prior_to_failed_commit.is_none() {
        return amdgpu::restore_cap(&mut state.pending_cap);
    }
    state.original.validate(&table)?;
    let mut pending = state.clone();
    pending.prior_to_failed_commit.get_or_insert(state.owned);
    if let Some(cap) = &mut pending.pending_cap {
        let _ = cap.adopt_external_value();
    } else {
        pending.pending_cap = PendingPowerCap::capture(device).ok().flatten();
    }
    record.write("scalar", &pending)?;
    let result = write(device, state.original, &mut state.pending_cap, true);
    if result.is_ok()
        || (current != state.original
            && amdgpu::read_table(device)
                .ok()
                .and_then(|od| state.original.read_owned(&od).ok())
                == Some(state.original))
    {
        state.prior_to_failed_commit = None;
        state.owned = state.original;
        record.write("scalar", &*state)?;
    }
    result
}

static STOPPING: AtomicBool = AtomicBool::new(false);
static CLEANING: AtomicUsize = AtomicUsize::new(0);
const SHUTDOWN_BUDGET: Duration = Duration::from_secs(2);

pub fn shutdown() {
    STOPPING.store(true, Ordering::Release);
    // A sysfs call (or another request holding LEASES) can block inside the
    // kernel. Keep NVIDIA/service teardown independent of every Radeon call.
    let (done, completion) = std::sync::mpsc::channel();
    let spawned = std::thread::Builder::new()
        .name("pburn-amd-shutdown".into())
        .spawn(move || {
            let active = {
                let mut leases = LEASES.lock().unwrap_or_else(|e| e.into_inner());
                leases.shutting_down = true;
                std::mem::take(&mut leases.active)
            };
            std::thread::scope(|scope| {
                for (device, mut lease) in active {
                    scope.spawn(move || {
                        let result = restore(&mut lease, lact_active(), amdgpu::change);
                        if let Err(e) = finish_recovery(&lease.record, result) {
                            crate::logging::error(&format!(
                                "Pending Radeon recovery on {}: {e:#}",
                                device.display()
                            ));
                        }
                    });
                }
            });
            while CLEANING.load(Ordering::Acquire) > 0 {
                std::thread::sleep(Duration::from_millis(25));
            }
            let _ = done.send(());
        });
    if spawned.is_err() || completion.recv_timeout(SHUTDOWN_BUDGET).is_err() {
        crate::logging::warn(
            "Radeon shutdown budget expired; unfinished scan records will be recovered on restart",
        );
    }
}

fn finish_recovery(record: &Record, result: Result<()>) -> Result<()> {
    match result {
        Ok(()) => record.clear(),
        Err(e) if e.is::<ControlChanged>() => {
            crate::logging::warn(&format!(
                "Radeon settings changed ownership; ending recovery: {e:#}"
            ));
            record.clear()
        }
        Err(e) => Err(e),
    }
}

fn recover_board(driver: &Path, bdf: &str, lact: bool, write: WriteOffset) -> Result<()> {
    let directory = File::open(device_path(driver, bdf)?)?;
    let device = PathBuf::from(format!("/proc/self/fd/{}", directory.as_raw_fd()));
    let record = Record::lock(&amd_recovery::directory(driver), bdf, &directory)?;
    let Some((kind, value)) = record.load()? else {
        crate::logging::warn(&format!(
            "Discarding Radeon recovery from a different boot or physical device at {bdf}"
        ));
        return record.clear();
    };
    let result = match kind.as_str() {
        "scalar" => {
            let mut state: Scalar = serde_json::from_value(value)?;
            if let Some(cap) = &mut state.pending_cap {
                cap.rebind(&device);
            }
            restore_scalar(&mut state, &device, &record, lact, write)
        }
        "boundaries" => {
            let mut trial: boundaries::Trial = serde_json::from_value(value)?;
            trial.rebind_cap(&device);
            trial.record = Some(record.clone());
            trial.restore(&device, lact)
        }
        "references" => {
            let mut trial: Trial = serde_json::from_value(value)?;
            trial.validate_recovery_image()?;
            trial.record = Some(record.clone());
            trial.restore(&device, lact)
        }
        unknown => bail!("Unknown Radeon recovery kind {unknown}"),
    };
    finish_recovery(&record, result)?;
    crate::logging::info(&format!("Finished orphaned Radeon scan recovery on {bdf}"));
    Ok(())
}

pub fn start_recovery() {
    let driver = Path::new(DRIVER);
    let entries = match std::fs::read_dir(amd_recovery::directory(driver)) {
        Ok(entries) => entries,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return,
        Err(e) => {
            crate::logging::warn(&format!("Cannot inspect Radeon recovery records: {e}"));
            return;
        }
    };
    for entry in entries.flatten() {
        let path = entry.path();
        let Some(bdf) = path
            .file_stem()
            .and_then(|s| s.to_str())
            .filter(|v| amdgpu::valid_bdf(v))
        else {
            continue;
        };
        if path.extension().and_then(|s| s.to_str()) != Some("json") {
            continue;
        }
        let bdf = bdf.to_owned();
        if let Err(e) = std::thread::Builder::new()
            .name(format!("pburn-recover-{bdf}"))
            .spawn(move || {
                let mut delay = Duration::from_secs(1);
                while !STOPPING.load(Ordering::Acquire) && path.try_exists().unwrap_or(true) {
                    match recover_board(driver, &bdf, lact_active(), amdgpu::change) {
                        Ok(()) => return,
                        Err(error) => crate::logging::warn(&format!(
                            "Pending Radeon recovery on {bdf}: {error:#}"
                        )),
                    }
                    std::thread::sleep(delay);
                    delay = (delay * 2).min(Duration::from_secs(60));
                }
            })
        {
            crate::logging::error(&format!("Could not start Radeon recovery: {e}"));
        }
    }
}

fn reap_device(device: &Path, lease: &mut Lease, lact: fn() -> bool, write: WriteOffset) -> bool {
    let now = Instant::now();
    let Err(error) = restore(lease, lact(), write).and_then(|()| lease.record.clear()) else {
        return false;
    };
    // A different owner or an unlinked physical device ends our authority.
    // Firmware table recovery must survive transient read/SMU reset failures.
    let detached = lease.device_dir.metadata().is_ok_and(|m| m.nlink() == 0);
    lease.cleanup_attempts = lease.cleanup_attempts.saturating_add(1);
    let retry = !detached && !error.is::<ControlChanged>();
    if detached || error.is::<ControlChanged>() {
        if let Err(e) = lease.record.clear() {
            crate::logging::error(&format!("Retiring orphan Radeon record: {e}"));
        }
    }
    if retry {
        let delay = Duration::from_millis(250 * (1 << (lease.cleanup_attempts - 1).min(8)));
        lease.next_cleanup = Some(now + delay);
    }
    let outcome = if retry {
        "retrying cleanup"
    } else {
        "cleanup unresolved; no further writes"
    };
    crate::logging::error(&format!(
            "AMD scan {}: {outcome} (attempt {}, original settings {:?}, pending original power cap {:?} µW): {error:#}",
            device.display(), lease.cleanup_attempts, lease.scalar.original, lease.scalar.pending_cap.as_ref().map(|cap| cap.original)
        ));
    retry
}

#[cfg(test)]
fn reap_leases(leases: &mut Leases, shutdown: bool, lact: fn() -> bool, write: WriteOffset) {
    leases.active.retain(|device, lease| {
        (!shutdown && lease.alive())
            || lease.next_cleanup.is_some_and(|time| time > Instant::now())
            || reap_device(device, lease, lact, write)
    });
}

// The scan owner may exit after its last socket request on a daemon started
// either interactively or by systemd. Only wake this monitor during scans.
fn monitor_leases() {
    loop {
        {
            let mut leases = LEASES.lock().unwrap_or_else(|e| e.into_inner());
            let expired: Vec<_> = leases
                .active
                .iter()
                .filter(|(_, l)| !l.alive())
                .map(|(p, _)| p.clone())
                .collect();
            for device in expired {
                let (send, receive) = std::sync::mpsc::channel::<Lease>();
                let target = device.clone();
                let worker = std::thread::Builder::new()
                    .name("pburn-amd-restore".into())
                    .spawn(move || {
                        if let Ok(mut lease) = receive.recv() {
                            while reap_device(&target, &mut lease, lact_active, amdgpu::change) {
                                if STOPPING.load(Ordering::Acquire) {
                                    break;
                                }
                                while lease.next_cleanup.is_some_and(|t| t > Instant::now())
                                    && !STOPPING.load(Ordering::Acquire)
                                {
                                    std::thread::sleep(Duration::from_millis(250));
                                }
                            }
                        }
                        CLEANING.fetch_sub(1, Ordering::Release);
                    });
                match worker {
                    Ok(_) => {
                        CLEANING.fetch_add(1, Ordering::Release);
                        let _ = send.send(leases.active.remove(&device).expect("expired lease"));
                    }
                    Err(e) => {
                        crate::logging::error(&format!("Could not start Radeon restore: {e}"))
                    }
                }
            }
            if leases.active.is_empty() {
                leases.monitor_running = false;
                return;
            }
        }
        std::thread::sleep(std::time::Duration::from_millis(250));
    }
}

pub fn handle(stream: &UnixStream, value: &Value) -> Result<Value> {
    ensure!(!STOPPING.load(Ordering::Acquire), "daemon is shutting down");
    let request: Request = serde_json::from_value(value.clone())?;
    // The profile engine only opens NVML devices. The per-BDF lease below
    // arbitrates Radeon writes without interrupting an unrelated NVIDIA GPU.
    let mut leases = LEASES.lock().unwrap_or_else(|e| e.into_inner());
    if !leases.monitor_running && !matches!(request, Request::Release { .. }) {
        std::thread::Builder::new()
            .name("pburn-amd-scan".into())
            .spawn(monitor_leases)?;
        leases.monitor_running = true;
    }
    execute(
        &mut leases,
        stream,
        request,
        Path::new(DRIVER),
        lact_active(),
        amdgpu::change,
    )
}

fn boundary_reply(device: &Path, state: BoundaryState, trial: &boundaries::Trial) -> Value {
    let mut reply = json!({"pci_bus_id": device.file_name().and_then(|s| s.to_str())});
    if trial.scalar {
        reply["offset_mv"] = json!(state.offsets[0]);
        if let Some(clock) = state.core {
            reply[trial.core_key()] = json!(clock);
        }
    } else {
        reply["offsets_mv"] = json!(state.offsets);
        if let Some(clock) = state.core {
            reply["core_mhz"] = json!(clock);
        }
    }
    reply
}
fn set_boundaries(
    leases: &mut Leases,
    stream: &UnixStream,
    pid: i32,
    device: &Path,
    expected: BoundaryState,
    target: BoundaryState,
    scalar: bool,
) -> Result<Value> {
    let lease = match leases.active.entry(device.to_owned()) {
        std::collections::btree_map::Entry::Occupied(e) => e.into_mut(),
        std::collections::btree_map::Entry::Vacant(e) => {
            ensure!(
                scalar || expected == target,
                "Acquire boundary trials at the original vector and clock"
            );
            let directory = File::open(device)?;
            let pinned = PathBuf::from(format!("/proc/self/fd/{}", directory.as_raw_fd()));
            let trial = boundaries::Trial::acquire(&pinned, expected, scalar)?;
            let baseline = ScanSettings {
                offset_mv: expected.offsets[0],
                sclk_offset_mhz: None,
                sclk_max_mhz: None,
                mclk_max_mhz: None,
            };
            let mut lease = Lease::new(stream, pid, device, directory, baseline, None)?;
            let mut trial = trial;
            trial.record = Some(lease.record.clone());
            lease.boundaries = Some(trial);
            e.insert(lease)
        }
    };
    let pinned = lease.target();
    let trial = lease
        .boundaries
        .as_mut()
        .context("GPU leased for a different scan")?;
    ensure!(
        trial.scalar == scalar,
        "Cannot mix scalar and per-boundary control in one lease"
    );
    let before = trial.owned;
    if let Err(error) = trial.set(&pinned, expected, target) {
        if trial.pending() || trial.owned != before {
            if let Err(cleanup) = trial.restore(&pinned, false) {
                bail!("{error:#}; restoring original voltage boundaries failed: {cleanup:#}");
            }
        }
        return Err(error);
    }
    Ok(boundary_reply(device, target, trial))
}

fn execute(
    leases: &mut Leases,
    stream: &UnixStream,
    request: Request,
    driver: &Path,
    lact: bool,
    write: WriteOffset,
) -> Result<Value> {
    let pid = getsockopt(stream, PeerCredentials)?.pid();
    ensure!(pid > 0, "missing AMD scan peer PID");
    let bdf = match &request {
        Request::Set { pci_bus_id, .. }
        | Request::SetBoundaries { pci_bus_id, .. }
        | Request::SetReferences { pci_bus_id, .. }
        | Request::Release { pci_bus_id } => pci_bus_id,
    };
    let device = device_path(driver, bdf)?;
    ensure!(!leases.shutting_down, "daemon is shutting down");
    if let Some(lease) = leases.active.get(&device) {
        ensure!(
            lease.pid == pid && lease.alive(),
            "AMD GPU already leased by another scan"
        );
    }
    if let Request::SetBoundaries {
        expected_offsets_mv,
        offsets_mv,
        expected_core_mhz,
        target_core_mhz,
        temporary,
        ..
    } = &request
    {
        ensure!(
            *temporary && !lact,
            "Boundary trials require temporary control without LACT"
        );
        ensure!(
            expected_core_mhz.is_some() == target_core_mhz.is_some(),
            "Specify both expected and target core clock"
        );
        return set_boundaries(
            leases,
            stream,
            pid,
            &device,
            BoundaryState {
                offsets: *expected_offsets_mv,
                core: *expected_core_mhz,
            },
            BoundaryState {
                offsets: *offsets_mv,
                core: *target_core_mhz,
            },
            false,
        );
    }
    let boundary_owner = leases
        .active
        .get(&device)
        .and_then(|lease| lease.boundaries.as_ref());
    if let Request::Set {
        offset_mv,
        expected_offset_mv,
        target_sclk_max_mhz,
        expected_sclk_max_mhz,
        target_sclk_offset_mhz,
        expected_sclk_offset_mhz,
        target_mclk_max_mhz,
        expected_mclk_max_mhz,
        temporary,
        ..
    } = &request
    {
        // With the typed kernel ABI, legacy scalar writes also use six-value CAS.
        // A scalar read of zone zero alone cannot detect another owner's shaped curve.
        let id = amdgpu::device_id(&device)?;
        if boundary_owner.is_some()
            || (boundaries::qualified(&id) && device.join(boundaries::NODE).try_exists()?)
        {
            ensure!(
                *temporary && !lact,
                "Scalar voltage trials require temporary control without LACT"
            );
            ensure!(
                target_mclk_max_mhz.is_none() && expected_mclk_max_mhz.is_none(),
                "Unsupported VRAM control on Radeon boundary devices"
            );
            let (exp, target) = if id == "0x7550" {
                ensure!(
                    target_sclk_max_mhz.is_none() && expected_sclk_max_mhz.is_none(),
                    "Absolute clock is unavailable on Navi48"
                );
                (*expected_sclk_offset_mhz, *target_sclk_offset_mhz)
            } else {
                ensure!(
                    target_sclk_offset_mhz.is_none() && expected_sclk_offset_mhz.is_none(),
                    "Signed clock is unavailable on Navi31"
                );
                (*expected_sclk_max_mhz, *target_sclk_max_mhz)
            };
            let mut od = amdgpu::read_table(&device)?;
            boundaries::status(&device, &id, &od, lact).restrict_scalar_range(&mut od);
            ensure!(
                exp.is_some() == target.is_some()
                    && od.offset_mv == Some(*expected_offset_mv)
                    && od.permits(*expected_offset_mv)
                    && od.permits(*offset_mv),
                "Stale or invalid scalar settings for Radeon boundary device"
            );
            return set_boundaries(
                leases,
                stream,
                pid,
                &device,
                BoundaryState {
                    offsets: [*expected_offset_mv; 6],
                    core: exp,
                },
                BoundaryState {
                    offsets: [*offset_mv; 6],
                    core: target,
                },
                true,
            );
        }
    }
    if boundary_owner.is_some() {
        ensure!(
            matches!(request, Request::Release { .. }),
            "GPU leased for a boundary trial"
        );
        let lease = leases
            .active
            .get_mut(&device)
            .expect("existing boundary lease");
        restore(lease, lact, write)?;
        let trial = lease.boundaries.as_ref().expect("existing boundary lease");
        let reply = boundary_reply(&device, trial.original, trial);
        lease.record.clear()?;
        leases.active.remove(&device);
        return Ok(reply);
    }
    if let Request::SetReferences {
        expected_references_q2,
        steps_down,
        expected_sclk_max_mhz,
        target_sclk_max_mhz,
        expected_offset_mv,
        target_offset_mv,
        temporary,
        ..
    } = &request
    {
        ensure!(
            *temporary && !lact,
            "Firmware reference trials require exclusive temporary control; stop LACT first"
        );
        ensure!(
            steps_down.iter().all(|step| *step <= MAX_STEPS),
            "Firmware reference steps exceed the trial cap"
        );
        ensure!(
            expected_sclk_max_mhz.is_some() == target_sclk_max_mhz.is_some(),
            "Supply the expected and target reference-trial core ceiling together"
        );
        ensure!(
            expected_offset_mv.is_some() == target_offset_mv.is_some(),
            "Supply the expected and target reference-trial voltage offset together"
        );
        let core = expected_sclk_max_mhz.zip(*target_sclk_max_mhz);
        let offset = expected_offset_mv.zip(*target_offset_mv);
        let lease = match leases.active.entry(device) {
            std::collections::btree_map::Entry::Occupied(e) => e.into_mut(),
            std::collections::btree_map::Entry::Vacant(e) => {
                ensure!(
                    *steps_down == [0; 5]
                        && expected_sclk_max_mhz == target_sclk_max_mhz
                        && expected_offset_mv == target_offset_mv,
                    "Acquire firmware reference trials using zero steps first"
                );
                let dir = File::open(e.key())?;
                let target = PathBuf::from(format!("/proc/self/fd/{}", dir.as_raw_fd()));
                let trial =
                    Trial::acquire(&target, *expected_references_q2, *expected_sclk_max_mhz)?;
                let lease = Lease::new(stream, pid, e.key(), dir, trial.clocks(), Some(trial))?;
                e.insert(lease)
            }
        };
        let target = lease.target();
        let trial = lease
            .references
            .as_mut()
            .context("GPU leased for an offset scan")?;
        let changed = trial
            .set(&target, *expected_references_q2, *steps_down, core)
            .and_then(|refs| {
                if let Some((expected, mv)) = offset {
                    trial.hold_offset(&target, expected, mv)?;
                }
                Ok(refs)
            });
        let refs = match changed {
            Ok(refs) => refs,
            Err(error) => {
                if trial.pending_recovery() {
                    if let Err(cleanup) = trial.restore(&target, lact) {
                        return Err(anyhow!(
                            "{error:#}; restoring original firmware table failed: {cleanup:#}"
                        ));
                    }
                }
                return Err(error);
            }
        };
        let mut reply = json!({"pci_bus_id":bdf.to_ascii_lowercase(),"references_q2":refs,"offset_mv":trial.offset()});
        if let Some(clock) = trial.core() {
            reply["sclk_max_mhz"] = json!(clock);
        }
        return Ok(reply);
    }
    if leases
        .active
        .get(&device)
        .is_some_and(|l| l.references.is_some())
    {
        ensure!(
            matches!(request, Request::Release { .. }),
            "GPU leased for a firmware reference trial"
        );
        let lease = leases
            .active
            .get_mut(&device)
            .expect("existing firmware lease");
        restore(lease, lact, write)?;
        let trial = lease.references.as_ref().expect("firmware lease");
        let mut reply = json!({"pci_bus_id":bdf.to_ascii_lowercase(),"references_q2":trial.original_references(),"offset_mv":trial.offset()});
        if let Some(clock) = trial.core() {
            reply["sclk_max_mhz"] = json!(clock);
        }
        lease.record.clear()?;
        leases.active.remove(&device);
        return Ok(reply);
    }
    let settings = match request {
        Request::SetReferences { .. } | Request::SetBoundaries { .. } => {
            unreachable!("handled above")
        }
        Request::Release { .. } => {
            let lease = leases
                .active
                .get_mut(&device)
                .context("no AMD scan lease")?;
            restore(lease, lact, write)?;
            lease.record.clear()?;
            leases
                .active
                .remove(&device)
                .expect("validated lease")
                .scalar
                .original
        }
        Request::Set {
            offset_mv,
            expected_offset_mv,
            expected_sclk_max_mhz,
            target_sclk_max_mhz,
            target_sclk_offset_mhz,
            expected_sclk_offset_mhz,
            expected_mclk_max_mhz,
            target_mclk_max_mhz,
            temporary,
            ..
        } => {
            ensure!(temporary, "AMD offsets require a temporary scan lease");
            ensure!(!lact, "LACT is managing GPU tuning");
            // Pin the sysfs directory throughout this lease. Replugging another
            // board at the same BDF must never redirect a scan or its rollback.
            let new_device = File::open(&device)?;
            let target = if let Some(lease) = leases.active.get(&device) {
                lease.target()
            } else {
                PathBuf::from(format!("/proc/self/fd/{}", new_device.as_raw_fd()))
            };
            let table = amdgpu::read_table(&target).context("reading amdgpu OverDrive")?;
            if let Some(reason) = table.reason() {
                bail!(reason);
            }
            let settings = ScanSettings {
                offset_mv,
                sclk_max_mhz: target_sclk_max_mhz,
                sclk_offset_mhz: target_sclk_offset_mhz,
                mclk_max_mhz: target_mclk_max_mhz,
            };
            ensure!(
                expected_sclk_max_mhz.is_some() == target_sclk_max_mhz.is_some(),
                "AMD clock ceiling and expected ceiling must be supplied together"
            );
            ensure!(
                target_mclk_max_mhz.is_some() == expected_mclk_max_mhz.is_some(),
                "VRAM ceiling and expected ceiling must be supplied together"
            );
            ensure!(
                expected_sclk_offset_mhz.is_some() == target_sclk_offset_mhz.is_some(),
                "Signed core offset and expected offset must be supplied together"
            );
            settings.validate(&table)?;
            let current = settings.read_owned(&table)?;
            ensure!(
                expected_sclk_offset_mhz == current.sclk_offset_mhz,
                "AMD signed core offset changed since last read"
            );
            ensure!(
                expected_mclk_max_mhz == current.mclk_max_mhz,
                "VRAM ceiling changed since last read"
            );
            ensure!(
                expected_offset_mv == current.offset_mv,
                "AMD offset changed since last read"
            );
            ensure!(
                expected_sclk_max_mhz == current.sclk_max_mhz,
                "AMD clock ceiling changed since last read"
            );
            let initial = leases
                .active
                .get(&device)
                .map_or(current, |l| l.scalar.original);
            if let Some(mhz) = target_mclk_max_mhz {
                ensure!(
                    initial.mclk_max_mhz.is_some_and(|original| mhz >= original),
                    "VRAM trials require a ceiling at or above the captured original"
                );
            }
            if let Some(mhz) = target_sclk_offset_mhz {
                ensure!(initial.sclk_offset_mhz.is_some_and(|original| mhz >= original), "AMD Performance requires a signed core offset at or above the captured original");
            }
            if let Some(mhz) = target_sclk_max_mhz {
                ensure!(
                    initial.sclk_max_mhz.is_some_and(|original| mhz >= original),
                    "AMD clock trials require a ceiling at or above the captured original"
                );
            }
            let lease = match leases.active.entry(device.clone()) {
                std::collections::btree_map::Entry::Occupied(e) => e.into_mut(),
                std::collections::btree_map::Entry::Vacant(e) => {
                    e.insert(Lease::new(stream, pid, &device, new_device, current, None)?)
                }
            };
            ensure!(
                current == lease.scalar.owned,
                "AMD offset changed externally; scan must stop"
            );
            ensure!(
                lease.scalar.prior_to_failed_commit.is_none(),
                "AMD scan requires rollback before another write"
            );
            if settings != current {
                // A commit can succeed even if readback subsequently fails. Keep
                // the attempted value under the lease until rollback is known.
                lease.scalar.owned = settings;
                lease.scalar.prior_to_failed_commit = Some(current);
                let mut receipt = lease.scalar.clone();
                receipt.pending_cap = PendingPowerCap::capture(&target)?;
                lease.record.write("scalar", &receipt)?;
                if let Err(e) = write(&target, settings, &mut lease.scalar.pending_cap, false) {
                    if let Err(cleanup) = restore(lease, lact, write) {
                        return Err(anyhow!(
                            "{e:#}; restoring original offset failed: {cleanup:#}"
                        ));
                    }
                    lease.scalar.owned = lease.scalar.original;
                    lease.scalar.prior_to_failed_commit = None;
                    lease.record.clear()?;
                    bail!("AMD offset change failed: {e:#}");
                }
                lease.scalar.prior_to_failed_commit = None;
                lease.record.write("scalar", &lease.scalar)?;
            }
            settings
        }
    };
    let mut result = json!({"pci_bus_id": device.file_name().and_then(|s|s.to_str()), "offset_mv": settings.offset_mv});
    if let Some(mhz) = settings.sclk_offset_mhz {
        result["sclk_offset_mhz"] = json!(mhz);
    }
    if let Some(mhz) = settings.sclk_max_mhz {
        result["sclk_max_mhz"] = json!(mhz);
    }
    if let Some(mhz) = settings.mclk_max_mhz {
        result["mclk_max_mhz"] = json!(mhz);
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::io::Read;
    use std::os::unix::net::UnixListener;
    use std::process::Command;

    const BDF: &str = "0000:2b:00.0";
    const CHILD_SOCKET: &str = "PENGUIN_BURNERD_AMD_TEST_PEER_SOCKET";

    fn set(expected: i32, new: i32) -> Request {
        Request::Set {
            pci_bus_id: BDF.into(),
            offset_mv: new,
            expected_offset_mv: expected,
            target_mclk_max_mhz: None,
            expected_mclk_max_mhz: None,
            target_sclk_offset_mhz: None,
            expected_sclk_offset_mhz: None,
            target_sclk_max_mhz: None,
            expected_sclk_max_mhz: None,
            temporary: true,
        }
    }
    fn release() -> Request {
        Request::Release {
            pci_bus_id: BDF.into(),
        }
    }

    fn voltage(device: &Path, mv: i32) -> Result<()> {
        fs::write(
            device.join("pp_od_clk_voltage"),
            format!("OD_VDDGFX_OFFSET:\n{mv}mV\nOD_RANGE:\nVDDGFX_OFFSET: -200mV 0mV\n"),
        )?;
        Ok(())
    }

    fn write_voltage(
        device: &Path,
        settings: ScanSettings,
        _pending: &mut Option<PendingPowerCap>,
        _restoring: bool,
    ) -> Result<()> {
        assert!(settings.sclk_max_mhz.is_none());
        voltage(device, settings.offset_mv)
    }

    // Re-executing the test binary gives the server a genuine foreign PID.
    #[test]
    fn offset_lifetime_is_bound_to_peer_and_physical_device() {
        if let Some(path) = std::env::var_os(CHILD_SOCKET) {
            let mut conn = UnixStream::connect(path).unwrap();
            conn.read_exact(&mut [0]).ok();
            return;
        }
        let root = tempfile::tempdir().unwrap();
        let device = root.path().join(BDF);
        fs::create_dir(&device).unwrap();
        fs::write(device.join("vendor"), "0x1002").unwrap();
        fs::write(device.join("device"), "0x7550").unwrap();
        voltage(&device, -10).unwrap();
        let socket = root.path().join("test.sock");
        let server = UnixListener::bind(&socket).unwrap();
        let mut child = Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "amd_rpc::tests::offset_lifetime_is_bound_to_peer_and_physical_device",
            ])
            .env(CHILD_SOCKET, &socket)
            .spawn()
            .unwrap();
        let (peer, _) = server.accept().unwrap();
        let (_, outsider) = UnixStream::pair().unwrap();
        let mut leases = Leases {
            active: BTreeMap::new(),
            shutting_down: false,
            monitor_running: false,
        };
        // Older kernels can still run the status path. Session acquisition must
        // fail before a mutation when SO_PEERPIDFD is genuinely unavailable.
        if matches!(
            getsockopt(&peer, PeerPidfd),
            Err(nix::errno::Errno::ENOPROTOOPT)
        ) {
            assert!(execute(
                &mut leases,
                &peer,
                set(-10, -20),
                root.path(),
                false,
                write_voltage
            )
            .is_err());
            child.kill().unwrap();
            child.wait().unwrap();
            return;
        }
        let mut run = |peer: &UnixStream, request| {
            execute(
                &mut leases,
                peer,
                request,
                root.path(),
                false,
                write_voltage,
            )
        };
        assert!(run(&peer, set(-10, -151)).is_err());
        assert!(run(&peer, set(0, -20)).is_err());
        assert_eq!(run(&peer, set(-10, -20)).unwrap()["offset_mv"], -20);
        assert!(run(&outsider, set(-20, -30)).is_err());
        assert!(run(&outsider, release()).is_err());
        assert_eq!(run(&peer, release()).unwrap()["offset_mv"], -10);
        run(&peer, set(-10, -20)).unwrap();
        // A third party changes the offset. Neither another rung nor release
        // may overwrite its setting.
        voltage(&device, -27).unwrap();
        assert!(run(&peer, set(-27, -30)).is_err());
        assert!(run(&peer, release()).is_err());
        assert_eq!(amdgpu::read_table(&device).unwrap().offset_mv, Some(-27));
        voltage(&device, -20).unwrap();
        child.kill().unwrap();
        child.wait().unwrap();
        let lease = leases.active.get(&device).unwrap();
        assert!(!lease.alive());
        // A different card appears at the same BDF before cleanup.
        let old = root.path().join("unplugged");
        fs::rename(&device, &old).unwrap();
        fs::create_dir(&device).unwrap();
        fs::write(device.join("device"), "0x73ff").unwrap();
        voltage(&device, -20).unwrap();
        reap_leases(&mut leases, false, || false, write_voltage);
        assert!(leases.active.is_empty());
        assert_eq!(amdgpu::read_table(&old).unwrap().offset_mv, Some(-10));
        assert_eq!(amdgpu::read_table(&device).unwrap().offset_mv, Some(-20));
    }

    fn unreliable_power_cap(
        device: &Path,
        settings: ScanSettings,
        pending: &mut Option<PendingPowerCap>,
        restoring: bool,
    ) -> Result<()> {
        let mv = settings.offset_mv;
        let failures = device.join("remaining-cap-failures");
        let cap = device.join("hwmon/hwmon4/power1_cap");
        amdgpu::change_with(
            device,
            settings,
            pending,
            restoring,
            |cmd| {
                if cmd == "c\n" {
                    fs::write(&cap, "300000000")?;
                    fs::write(
                        device.join("pp_od_clk_voltage"),
                        format!(
                            "OD_VDDGFX_OFFSET:\n{mv}mV\nOD_RANGE:\nVDDGFX_OFFSET: -200mV 0mV\n"
                        ),
                    )?;
                }
                Ok(())
            },
            |path, value| {
                let count: u32 = fs::read_to_string(&failures)?.parse().unwrap();
                if count > 0 {
                    fs::write(&failures, (count - 1).to_string())?;
                    return Err(std::io::Error::from_raw_os_error(libc::EIO));
                }
                fs::write(path, value.to_string())
            },
        )
    }

    #[test]
    fn failed_power_cap_restoration_carries_original_through_release_and_death() {
        let (_, peer) = UnixStream::pair().unwrap();
        if matches!(
            getsockopt(&peer, PeerPidfd),
            Err(nix::errno::Errno::ENOPROTOOPT)
        ) {
            return;
        }
        for cleanup in ["release", "death", "exhausted", "external"] {
            let root = tempfile::tempdir().unwrap();
            let d = root.path().join(BDF);
            let hwmon = d.join("hwmon/hwmon4");
            fs::create_dir_all(&hwmon).unwrap();
            fs::write(d.join("vendor"), "0x1002").unwrap();
            fs::write(d.join("device"), "0x7550").unwrap();
            fs::write(hwmon.join("name"), "amdgpu").unwrap();
            let cap = hwmon.join("power1_cap");
            fs::write(&cap, "190000000").unwrap();
            fs::write(d.join("remaining-cap-failures"), "2").unwrap();
            voltage(&d, -10).unwrap();
            let mut leases = Leases {
                active: BTreeMap::new(),
                shutting_down: false,
                monitor_running: false,
            };
            let attempt = execute(
                &mut leases,
                &peer,
                set(-10, -20),
                root.path(),
                false,
                unreliable_power_cap,
            );
            assert!(attempt.is_err());
            assert_eq!(fs::read_to_string(&cap).unwrap(), "300000000");
            assert_eq!(amdgpu::read_table(&d).unwrap().offset_mv, Some(-10));
            assert_eq!(
                leases.active[&d]
                    .scalar
                    .pending_cap
                    .as_ref()
                    .unwrap()
                    .original,
                190000000
            );
            match cleanup {
                "release" => {
                    execute(
                        &mut leases,
                        &peer,
                        release(),
                        root.path(),
                        false,
                        unreliable_power_cap,
                    )
                    .unwrap();
                }
                "death" | "exhausted" => {
                    // A hung-up descriptor signals the dead peer. The real
                    // foreign PID / pidfd case is exercised in the socket test.
                    let (closed, fd) = UnixStream::pair().unwrap();
                    drop(closed);
                    leases.active.get_mut(&d).unwrap().fd = fd.into();
                    // The voltage is already restored. Only the cap readback still needs retrying.
                    fs::write(&cap, "temporarily unreadable").unwrap();
                    if cleanup == "exhausted" {
                        for _ in 0..6 {
                            leases.active.get_mut(&d).unwrap().next_cleanup = None;
                            reap_leases(&mut leases, false, || false, unreliable_power_cap);
                        }
                        assert_eq!(leases.active[&d].cleanup_attempts, 6);
                        assert_eq!(fs::read_to_string(&cap).unwrap(), "temporarily unreadable");
                        assert_eq!(amdgpu::read_table(&d).unwrap().offset_mv, Some(-10));
                    }
                    if cleanup == "death" {
                        reap_leases(&mut leases, false, || false, unreliable_power_cap);
                    }
                    let lease = leases.active.get_mut(&d).unwrap();
                    assert!(lease.cleanup_attempts >= 1);
                    assert!(lease.next_cleanup.unwrap() > Instant::now());
                    lease.next_cleanup = None;
                    fs::write(&cap, "300000000").unwrap();
                    reap_leases(&mut leases, false, || false, unreliable_power_cap);
                }
                _ => {
                    fs::write(&cap, "175000000").unwrap();
                    let error = execute(
                        &mut leases,
                        &peer,
                        release(),
                        root.path(),
                        false,
                        unreliable_power_cap,
                    )
                    .unwrap_err();
                    assert!(error.is::<ControlChanged>());
                    assert_eq!(fs::read_to_string(&cap).unwrap(), "175000000");
                    assert_eq!(amdgpu::read_table(&d).unwrap().offset_mv, Some(-10));
                    continue;
                }
            }
            assert!(leases.active.is_empty());
            assert_eq!(fs::read_to_string(&cap).unwrap(), "190000000");
            assert_eq!(amdgpu::read_table(&d).unwrap().offset_mv, Some(-10));
        }
    }
    fn clock_table(mv: i32, mhz: i32, memory: i32) -> String {
        format!("OD_SCLK:\n0: 500Mhz\n1: {mhz}Mhz\nOD_MCLK:\n1: {memory}Mhz\nOD_VDDGFX_OFFSET:\n{mv}mV\nOD_RANGE:\nSCLK: 500Mhz 3000Mhz\nMCLK: 674Mhz 1200Mhz\n")
    }

    fn emulate_clock_commit(
        device: &Path,
        settings: ScanSettings,
        pending: &mut Option<PendingPowerCap>,
        restoring: bool,
    ) -> Result<()> {
        let od = device.join("pp_od_clk_voltage");
        let start = amdgpu::read_table(device)?;
        let mut mv = start.offset_mv.unwrap();
        let mut mhz = start.sclk_max_mhz.unwrap();
        let mut memory = start.mclk_max_mhz.unwrap();
        amdgpu::change_with(
            device,
            settings,
            pending,
            restoring,
            |cmd| {
                let parts: Vec<_> = cmd.split_whitespace().collect();
                match parts.as_slice() {
                    ["vo", value] => mv = value.parse().unwrap(),
                    ["m", "1", value] => memory = value.parse().unwrap(),
                    ["s", "1", value] => mhz = value.parse().unwrap(),
                    ["c"] => {
                        if device.join("partial-commit").exists() {
                            fs::remove_file(device.join("partial-commit"))?;
                            mhz = start.sclk_max_mhz.unwrap();
                        }
                        fs::write(&od, clock_table(mv, mhz, memory))?;
                    }
                    _ => panic!("unexpected sysfs command {cmd}"),
                }
                Ok(())
            },
            |path, value| fs::write(path, value.to_string()),
        )
    }

    #[test]
    fn navi23_clock_trial_verifies_and_restores_its_joint_settings() {
        let root = tempfile::tempdir().unwrap();
        let d = root.path().join(BDF);
        fs::create_dir(&d).unwrap();
        for (file, value) in [
            ("vendor", "0x1002"),
            ("device", "0x73ff"),
            ("revision", "0xc1"),
        ] {
            fs::write(d.join(file), value).unwrap();
        }
        let (_, peer) = UnixStream::pair().unwrap();
        if matches!(
            getsockopt(&peer, PeerPidfd),
            Err(nix::errno::Errno::ENOPROTOOPT)
        ) {
            return;
        }
        let od = d.join("pp_od_clk_voltage");
        for end in ["release", "death", "partial-commit", "external"] {
            fs::write(&od, clock_table(0, 2491, 1000)).unwrap();
            let mut leases = Leases {
                active: BTreeMap::new(),
                shutting_down: false,
                monitor_running: false,
            };
            let request = |expected_mhz, mhz, expected_mv, mv| Request::Set {
                pci_bus_id: BDF.into(),
                offset_mv: mv,
                expected_offset_mv: expected_mv,
                target_mclk_max_mhz: Some(if mv < 0 { 1050 } else { 1000 }),
                expected_mclk_max_mhz: Some(if expected_mv < 0 { 1050 } else { 1000 }),
                target_sclk_offset_mhz: None,
                expected_sclk_offset_mhz: None,
                target_sclk_max_mhz: Some(mhz),
                expected_sclk_max_mhz: Some(expected_mhz),
                temporary: true,
            };
            let mut run = |req| {
                execute(
                    &mut leases,
                    &peer,
                    req,
                    root.path(),
                    false,
                    emulate_clock_commit,
                )
            };
            assert!(run(request(2491, 3001, 0, -10)).is_err());
            assert!(run(request(2491, 2400, 0, -10)).is_err());
            assert!(run(request(2490, 2500, 0, -10)).is_err());
            assert_eq!(
                run(request(2491, 2491, 0, 0)).unwrap()["sclk_max_mhz"],
                2491
            );
            if end == "partial-commit" {
                fs::write(d.join(end), "1").unwrap();
                assert!(run(request(2491, 2541, 0, -10))
                    .unwrap_err()
                    .to_string()
                    .contains("readback"));
                run(release()).unwrap();
            } else {
                assert_eq!(
                    run(request(2491, 2541, 0, -10)).unwrap()["sclk_max_mhz"],
                    2541
                );
                assert!(run(set(-10, -20)).is_err());
                assert_eq!(amdgpu::read_table(&d).unwrap().sclk_max_mhz, Some(2541));
                match end {
                    "release" => {
                        assert_eq!(run(release()).unwrap()["sclk_max_mhz"], 2491);
                    }
                    "death" => {
                        let (closed, fd) = UnixStream::pair().unwrap();
                        drop(closed);
                        leases.active.get_mut(&d).unwrap().fd = fd.into();
                        reap_leases(&mut leases, false, || false, emulate_clock_commit);
                    }
                    _ => {
                        fs::write(&od, clock_table(-10, 2541, 1060)).unwrap();
                        assert!(run(release()).unwrap_err().is::<ControlChanged>());
                        assert_eq!(
                            fs::read_to_string(&od).unwrap(),
                            clock_table(-10, 2541, 1060)
                        );
                        continue;
                    }
                }
            }
            assert!(leases.active.is_empty());
            assert_eq!(fs::read_to_string(&od).unwrap(), clock_table(0, 2491, 1000));
        }
    }

    fn signed_od(mv: i32, clock: i32) -> String {
        format!("OD_SCLK_OFFSET:\n{clock}Mhz\nOD_VDDGFX_OFFSET:\n{mv}mV\nOD_RANGE:\nSCLK_OFFSET: -500Mhz 1000Mhz\nVDDGFX_OFFSET: -200mV 0mV\n")
    }

    fn signed_commit(
        d: &Path,
        settings: ScanSettings,
        cap: &mut Option<PendingPowerCap>,
        restoring: bool,
    ) -> Result<()> {
        let before = amdgpu::read_table(d)?;
        let mut mv = before.offset_mv.unwrap();
        let mut mhz = before.sclk_offset_mhz.unwrap();
        amdgpu::change_with(
            d,
            settings,
            cap,
            restoring,
            |cmd| {
                match cmd.split_whitespace().collect::<Vec<_>>().as_slice() {
                    ["vo", n] => mv = n.parse().unwrap(),
                    ["s", n] => mhz = n.parse().unwrap(),
                    ["c"] => {
                        if d.join("partial").exists() {
                            fs::remove_file(d.join("partial"))?;
                            mhz = before.sclk_offset_mhz.unwrap();
                        }
                        fs::write(d.join("pp_od_clk_voltage"), signed_od(mv, mhz))?;
                        fs::write(d.join("hwmon/hwmon0/power1_cap"), "300000000")?;
                    }
                    _ => panic!("invalid SMU14 command {cmd}"),
                }
                Ok(())
            },
            |path, value| fs::write(path, value.to_string()),
        )
    }

    #[test]
    fn signed_core_lease_handles_negative_original_cap_partial_commit_and_peer_death() {
        let root = tempfile::tempdir().unwrap();
        let d = root.path().join(BDF);
        let hw = d.join("hwmon/hwmon0");
        fs::create_dir_all(&hw).unwrap();
        for (attr, value) in [("vendor", "0x1002"), ("device", "0x7550")] {
            fs::write(d.join(attr), value).unwrap();
        }
        for (attr, value) in [
            ("name", "amdgpu"),
            ("power1_cap", "190000000"),
            ("power1_cap_default", "300000000"),
        ] {
            fs::write(hw.join(attr), value).unwrap();
        }
        let (_, peer) = UnixStream::pair().unwrap();
        if matches!(
            getsockopt(&peer, PeerPidfd),
            Err(nix::errno::Errno::ENOPROTOOPT)
        ) {
            return;
        }
        let request = |mv, clock, expected| {
            json!({"method":"amd_set_offset","pci_bus_id":BDF,"offset_mv":mv,"expected_offset_mv":0,
            "target_sclk_offset_mhz":clock,"expected_sclk_offset_mhz":expected,"temporary":true})
        };
        for original in [-75, 300] {
            let mut leases = Leases {
                active: BTreeMap::new(),
                monitor_running: false,
                shutting_down: false,
            };
            let od = d.join("pp_od_clk_voltage");
            fs::write(&od, signed_od(0, original)).unwrap();
            let mut run = |value| {
                execute(
                    &mut leases,
                    &peer,
                    serde_json::from_value(value).unwrap(),
                    root.path(),
                    false,
                    signed_commit,
                )
            };
            for (field, val) in [
                ("expected_sclk_offset_mhz", Value::Null),
                ("target_sclk_offset_mhz", json!(1001)),
                ("expected_sclk_offset_mhz", json!(original + 1)),
            ] {
                let mut bad = request(-10, original + 25, original);
                bad[field] = val;
                assert!(run(bad).is_err());
            }
            for field in ["sclk_max_mhz", "mclk_max_mhz"] {
                let mut bad = request(-10, original + 25, original);
                bad[format!("expected_{field}")] = json!(1000);
                bad[format!("target_{field}")] = json!(1025);
                assert!(run(bad).is_err());
            }
            assert_eq!(fs::read_to_string(&od).unwrap(), signed_od(0, original));
            assert_eq!(
                run(request(0, original, original)).unwrap()["sclk_offset_mhz"],
                original
            );
            fs::write(d.join("partial"), "1").unwrap();
            assert!(run(request(-10, original + 25, original))
                .unwrap_err()
                .to_string()
                .contains("readback"));
            assert_eq!(fs::read_to_string(&od).unwrap(), signed_od(0, original));
            assert_eq!(
                fs::read_to_string(hw.join("power1_cap")).unwrap(),
                "190000000"
            );
            assert_eq!(
                run(request(-10, original + 25, original)).unwrap()["sclk_offset_mhz"],
                original + 25
            );
            assert_eq!(
                fs::read_to_string(&od).unwrap(),
                signed_od(-10, original + 25)
            );
            fs::write(&od, signed_od(-10, original + 7)).unwrap();
            assert!(run(json!({"method":"amd_release_offset","pci_bus_id":BDF}))
                .unwrap_err()
                .is::<ControlChanged>());
            assert_eq!(
                fs::read_to_string(&od).unwrap(),
                signed_od(-10, original + 7)
            );
            fs::write(&od, signed_od(-10, original + 25)).unwrap();
            if original < 0 {
                assert_eq!(
                    run(json!({"method":"amd_release_offset","pci_bus_id":BDF})).unwrap()
                        ["sclk_offset_mhz"],
                    original
                );
            } else {
                let (closed, fd) = UnixStream::pair().unwrap();
                drop(closed);
                leases.active.get_mut(&d).unwrap().fd = fd.into();
                reap_leases(&mut leases, false, || false, signed_commit);
            }
            assert!(leases.active.is_empty());
            assert_eq!(fs::read_to_string(&od).unwrap(), signed_od(0, original));
            assert_eq!(
                fs::read_to_string(hw.join("power1_cap")).unwrap(),
                "190000000"
            );
        }
    }

    #[test]
    fn reference_lease_holds_a_global_offset_and_restores_it_on_release() {
        use crate::gpu::amdgpu::references::tests::{fixture, use_simulated_offset, Q2};
        let root = tempfile::tempdir().unwrap();
        let d = root.path().join(BDF);
        let original = fixture(&d);
        let (_, peer) = UnixStream::pair().unwrap();
        if matches!(
            getsockopt(&peer, PeerPidfd),
            Err(nix::errno::Errno::ENOPROTOOPT)
        ) {
            return;
        }
        let mut leases = Leases {
            active: BTreeMap::new(),
            monitor_running: false,
            shutting_down: false,
        };
        let request = |expected, target| Request::SetReferences {
            pci_bus_id: BDF.into(),
            expected_references_q2: Q2,
            steps_down: [0; 5],
            expected_sclk_max_mhz: None,
            target_sclk_max_mhz: None,
            expected_offset_mv: expected,
            target_offset_mv: target,
            temporary: true,
        };
        let run = |leases: &mut Leases, req| {
            execute(leases, &peer, req, root.path(), false, write_voltage)
        };
        // Acquisition captures the starting offset; the undervolt follows.
        assert!(run(&mut leases, request(Some(0), Some(-20))).is_err());
        assert!(run(&mut leases, request(Some(0), None)).is_err());
        assert_eq!(
            run(&mut leases, request(Some(0), Some(0))).unwrap()["offset_mv"],
            json!(0)
        );
        let lease = leases.active.get_mut(&d).unwrap();
        use_simulated_offset(lease.references.as_mut().unwrap());
        assert_eq!(
            run(&mut leases, request(Some(0), Some(-20))).unwrap()["offset_mv"],
            json!(-20)
        );
        assert_eq!(amdgpu::read_table(&d).unwrap().offset_mv, Some(-20));
        let reply = run(&mut leases, release()).unwrap();
        assert_eq!(reply["offset_mv"], json!(0));
        assert_eq!(reply["references_q2"], json!(Q2));
        assert_eq!(amdgpu::read_table(&d).unwrap().offset_mv, Some(0));
        assert_eq!(fs::read(d.join("pp_table")).unwrap(), original);
        assert!(leases.active.is_empty());
    }

    #[test]
    fn reference_lease_excludes_offset_writes_and_restores_on_owner_death() {
        use crate::gpu::amdgpu::references::tests::{fixture, Q2};
        let root = tempfile::tempdir().unwrap();
        let d = root.path().join(BDF);
        let original = fixture(&d);
        let (_, peer) = UnixStream::pair().unwrap();
        if matches!(
            getsockopt(&peer, PeerPidfd),
            Err(nix::errno::Errno::ENOPROTOOPT)
        ) {
            return;
        }
        let mut leases = Leases {
            active: BTreeMap::new(),
            monitor_running: false,
            shutting_down: false,
        };
        let request = |steps| Request::SetReferences {
            pci_bus_id: BDF.into(),
            expected_references_q2: Q2,
            steps_down: steps,
            expected_sclk_max_mhz: None,
            target_sclk_max_mhz: None,
            expected_offset_mv: None,
            target_offset_mv: None,
            temporary: true,
        };
        let mut run = |req| execute(&mut leases, &peer, req, root.path(), false, write_voltage);
        assert!(run(request([1; 5])).is_err());
        assert_eq!(run(request([0; 5])).unwrap()["references_q2"], json!(Q2));
        assert!(run(set(0, -5)).is_err());
        assert_eq!(
            run(request([1, 0, 0, 0, 0])).unwrap()["references_q2"],
            json!([2975, 3400, 3800, 4200, 4800])
        );
        assert_eq!(run(release()).unwrap()["references_q2"], json!(Q2));
        run(set(0, 0)).unwrap();
        assert!(run(request([0; 5])).is_err());
        run(release()).unwrap();
        run(request([0; 5])).unwrap();
        run(request([0, 2, 0, 0, 0])).unwrap();
        let (closed, fd) = UnixStream::pair().unwrap();
        drop(closed);
        leases.active.get_mut(&d).unwrap().fd = fd.into();
        reap_leases(&mut leases, false, || false, write_voltage);
        assert!(leases.active.is_empty());
        assert_eq!(fs::read(d.join("pp_table")).unwrap(), original);
    }

    #[test]
    fn combined_reference_lease_gates_and_restores_clock_on_release_and_peer_death() {
        use crate::gpu::amdgpu::references::tests::{fixture, use_simulated_clock, Q2};
        let root = tempfile::tempdir().unwrap();
        let d = root.path().join(BDF);
        let original = fixture(&d);
        assert!(amdgpu::cards(root.path(), false).unwrap()[0].can_test_reference_clocks);
        assert!(!amdgpu::cards(root.path(), true).unwrap()[0].can_test_reference_clocks);
        let (_, peer) = UnixStream::pair().unwrap();
        if matches!(
            getsockopt(&peer, PeerPidfd),
            Err(nix::errno::Errno::ENOPROTOOPT)
        ) {
            return;
        }
        let mut leases = Leases {
            active: BTreeMap::new(),
            monitor_running: false,
            shutting_down: false,
        };
        let run = |leases: &mut Leases, req| {
            execute(leases, &peer, req, root.path(), false, write_voltage)
        };
        let request = |refs, steps, expected, target| Request::SetReferences {
            pci_bus_id: BDF.into(),
            expected_references_q2: refs,
            steps_down: steps,
            expected_sclk_max_mhz: expected,
            target_sclk_max_mhz: target,
            expected_offset_mv: None,
            target_offset_mv: None,
            temporary: true,
        };
        for (start, end) in [
            (None, Some(2491)),
            (Some(2492), Some(2492)),
            (Some(2491), Some(2591)),
        ] {
            assert!(run(&mut leases, request(Q2, [0; 5], start, end)).is_err());
            assert!(leases.active.is_empty());
        }
        for owner_died in [false, true] {
            let at_base = Some(2491);
            let raised = Some(2516);
            let steps = [1, 0, 0, 0, 0];
            assert_eq!(
                run(&mut leases, request(Q2, [0; 5], at_base, at_base)).unwrap()["sclk_max_mhz"],
                2491
            );
            let trial = leases
                .active
                .get_mut(&d)
                .unwrap()
                .references
                .as_mut()
                .unwrap();
            use_simulated_clock(trial);
            for (expected, target) in [
                (at_base, Some(2490)),
                (Some(2490), raised),
                (at_base, Some(3001)),
                (None, None),
            ] {
                assert!(run(&mut leases, request(Q2, steps, expected, target)).is_err());
                assert_eq!(fs::read(d.join("pp_table")).unwrap(), original);
            }
            let reply = run(&mut leases, request(Q2, steps, at_base, raised)).unwrap();
            let refs = serde_json::from_value(reply["references_q2"].clone()).unwrap();
            assert_eq!(reply["sclk_max_mhz"], 2516);
            assert!(run(&mut leases, request(Q2, steps, raised, Some(2566))).is_err());
            let unchanged = fs::read(d.join("pp_table")).unwrap();
            let reply = run(&mut leases, request(refs, steps, raised, Some(2541))).unwrap();
            assert_eq!(reply["sclk_max_mhz"], 2541);
            assert_eq!(fs::read(d.join("pp_table")).unwrap(), unchanged);
            if owner_died {
                let (closed, fd) = UnixStream::pair().unwrap();
                drop(closed);
                leases.active.get_mut(&d).unwrap().fd = fd.into();
                reap_leases(&mut leases, false, || false, write_voltage);
            } else {
                let reply = run(&mut leases, release()).unwrap();
                assert_eq!(reply["sclk_max_mhz"], 2491);
                assert_eq!(reply["references_q2"], json!(Q2));
            }
            assert!(leases.active.is_empty());
            assert_eq!(amdgpu::read_table(&d).unwrap().sclk_max_mhz, Some(2491));
            assert_eq!(fs::read(d.join("pp_table")).unwrap(), original);
        }
    }

    #[test]
    fn typed_boundary_rpc_restores_peer_lease_and_rejects_mixed_scalar_writes() {
        use boundaries::tests::{emulate, fixture, render, STOCK};
        let tmp = tempfile::tempdir().unwrap();
        let d = tmp.path().join(BDF);
        fixture(&d, "0x7550").unwrap();
        let (_, peer) = UnixStream::pair().unwrap();
        if matches!(
            getsockopt(&peer, PeerPidfd),
            Err(nix::errno::Errno::ENOPROTOOPT)
        ) {
            return;
        }
        let mut leases = Leases {
            active: BTreeMap::new(),
            monitor_running: false,
            shutting_down: false,
        };
        let run = |leases: &mut Leases, req| {
            execute(leases, &peer, req, tmp.path(), false, write_voltage)
        };
        let b = |expected, target, old_clock, new_clock| {
            serde_json::from_value(json!({
            "method":"amd_set_boundaries","pci_bus_id":BDF,"expected_offsets_mv":expected,
            "offsets_mv":target,"expected_core_mhz":old_clock,"target_core_mhz":new_clock,"temporary":true
        })).unwrap()
        };
        let new = [-10, -9, -8, -7, -6, -5];
        assert!(!amdgpu::cards(tmp.path(), false).unwrap()[0].can_set_offset);
        assert!(run(&mut leases, set(0, 0)).is_err());
        assert!(run(&mut leases, b(STOCK, new, Some(-25), Some(-25))).is_err());
        assert!(run(&mut leases, b(STOCK, STOCK, Some(0), Some(0))).is_err());
        assert!(run(&mut leases, b(STOCK, STOCK, Some(-25), None)).is_err());
        assert!(leases.active.is_empty());
        for died in [true, false] {
            let start = run(&mut leases, b(STOCK, STOCK, Some(-25), Some(-25))).unwrap();
            assert_eq!(start["core_mhz"], -25);
            emulate(
                leases
                    .active
                    .get_mut(&d)
                    .unwrap()
                    .boundaries
                    .as_mut()
                    .unwrap(),
            );
            assert!(run(&mut leases, set(0, 0)).is_err());
            let reply = run(&mut leases, b(STOCK, new, Some(-25), Some(0))).unwrap();
            assert_eq!(reply["offsets_mv"], json!(new));
            assert_eq!(reply["core_mhz"], 0);
            if died {
                let (closed, fd) = UnixStream::pair().unwrap();
                drop(closed);
                leases.active.get_mut(&d).unwrap().fd = fd.into();
                reap_leases(&mut leases, false, || false, write_voltage);
            } else {
                let reply = run(&mut leases, release()).unwrap();
                assert_eq!(reply["offsets_mv"], json!(STOCK));
                assert_eq!(reply["core_mhz"], -25);
            }
            assert!(leases.active.is_empty());
            assert_eq!(
                fs::read_to_string(d.join(boundaries::NODE)).unwrap(),
                render(STOCK)
            );
            assert_eq!(amdgpu::read_table(&d).unwrap().sclk_offset_mhz, Some(-25));
        }
        fs::write(d.join(boundaries::NODE), render([0; 6])).unwrap();
        assert!(amdgpu::cards(tmp.path(), false).unwrap()[0].can_set_offset);
        assert_eq!(run(&mut leases, set(0, 0)).unwrap()["offset_mv"], 0);
        emulate(
            leases
                .active
                .get_mut(&d)
                .unwrap()
                .boundaries
                .as_mut()
                .unwrap(),
        );
        assert!(run(&mut leases, b([0; 6], [0; 6], None, None)).is_err());
        assert_eq!(run(&mut leases, set(0, -10)).unwrap()["offset_mv"], -10);
        assert_eq!(
            fs::read_to_string(d.join(boundaries::NODE)).unwrap(),
            render([-10; 6])
        );
        assert_eq!(run(&mut leases, release()).unwrap()["offset_mv"], 0);
        fs::remove_file(d.join(boundaries::NODE)).unwrap();
        let card = amdgpu::cards(tmp.path(), false).unwrap().pop().unwrap();
        assert!(card.can_set_offset && !card.boundaries.can_test_boundaries);
        assert!(card
            .boundaries
            .boundary_reason
            .unwrap()
            .contains(boundaries::NODE));
    }

    #[test]
    fn patched_scalar_status_and_rpc_require_the_same_six_way_range() {
        let (_, peer) = UnixStream::pair().unwrap();
        let mut leases = Leases {
            active: BTreeMap::new(),
            monitor_running: false,
            shutting_down: false,
        };
        for id in ["0x744c", "0x7550"] {
            let tmp = tempfile::tempdir().unwrap();
            let d = tmp.path().join(BDF);
            boundaries::tests::fixture(&d, id).unwrap();
            let node = d.join(boundaries::NODE);
            let rows = boundaries::tests::render([0; 6]).replace("-120 0", "-200 10");
            let cases = [
                (rows.clone(), Some(-150), -151), // software floor
                (rows.replace("5 0 -200 10", "5 0 -37 10"), Some(-37), -38),
                (rows.replace("5 0 -200 10", "5 0 0 10"), None, 0),
            ];
            for (table, minimum, denied) in cases {
                fs::write(&node, &table).unwrap();
                let card = amdgpu::cards(tmp.path(), false).unwrap().pop().unwrap();
                assert!(card.boundaries.can_test_boundaries);
                assert_eq!(
                    (
                        card.od.min_offset_mv,
                        card.od.max_offset_mv,
                        card.can_set_offset
                    ),
                    (minimum, minimum.map(|_| 0), minimum.is_some())
                );
                let err = execute(
                    &mut leases,
                    &peer,
                    set(0, denied),
                    tmp.path(),
                    false,
                    write_voltage,
                )
                .unwrap_err();
                assert!(
                    err.to_string().contains("invalid scalar settings"),
                    "{err:#}"
                );
                assert!(leases.active.is_empty());
                assert_eq!(fs::read_to_string(&node).unwrap(), table);
            }
        }
    }

    #[test]
    fn abrupt_loss_during_scalar_commit_restores_only_known_fields_on_the_same_board() {
        let (_, peer) = UnixStream::pair().unwrap();
        if matches!(
            getsockopt(&peer, PeerPidfd),
            Err(nix::errno::Errno::ENOPROTOOPT)
        ) {
            return;
        }
        for scenario in [
            "known mixed",
            "foreign clock",
            "replug",
            "new boot",
            "unreadable",
        ] {
            let root = tempfile::tempdir().unwrap();
            let d = root.path().join(BDF);
            fs::create_dir(&d).unwrap();
            fs::write(d.join("vendor"), "0x1002").unwrap();
            fs::write(d.join("device"), "0x7550").unwrap();
            let hw = d.join("hwmon/hwmon0");
            fs::create_dir_all(&hw).unwrap();
            fs::write(hw.join("name"), "amdgpu").unwrap();
            fs::write(hw.join("power1_cap"), "190000000").unwrap();
            fs::write(hw.join("power1_cap_default"), "300000000").unwrap();
            let od = d.join("pp_od_clk_voltage");
            fs::write(&od, signed_od(0, -25)).unwrap();
            let request = serde_json::from_value(json!({"method":"amd_set_offset","pci_bus_id":BDF,"offset_mv":-20,
                "expected_offset_mv":0,"target_sclk_offset_mhz":25,"expected_sclk_offset_mhz":-25,"temporary":true})).unwrap();
            let mut leases = Leases {
                active: BTreeMap::new(),
                monitor_running: false,
                shutting_down: false,
            };
            let abrupt = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                execute(
                    &mut leases,
                    &peer,
                    request,
                    root.path(),
                    false,
                    |p, settings, _, _| {
                        fs::write(
                            p.join("pp_od_clk_voltage"),
                            signed_od(settings.offset_mv, -25),
                        )?;
                        panic!("simulated daemon loss inside firmware commit")
                    },
                )
                .unwrap()
            }));
            assert!(abrupt.is_err());
            let receipt = amd_recovery::directory(root.path()).join(format!("{BDF}.json"));
            assert!(receipt.is_file());
            assert_eq!(receipt.metadata().unwrap().mode() & 0o077, 0);
            assert!(!fs::read_to_string(&receipt)
                .unwrap()
                .contains("/proc/self/fd"));
            assert!(recover_board(root.path(), BDF, false, signed_commit).is_err()); // live daemon holds lock
            drop(leases);
            match scenario {
                "foreign clock" => fs::write(&od, signed_od(-20, 12)).unwrap(),
                "replug" => {
                    fs::rename(&d, root.path().join("old")).unwrap();
                    fs::create_dir(&d).unwrap();
                    fs::write(d.join("vendor"), "0x1002").unwrap();
                    fs::write(d.join("device"), "0x7550").unwrap();
                    fs::write(&od, signed_od(-20, -25)).unwrap();
                }
                "new boot" => {
                    let mut image: Value =
                        serde_json::from_slice(&fs::read(&receipt).unwrap()).unwrap();
                    image["board"]["boot"] = json!("different boot");
                    fs::write(&receipt, serde_json::to_vec(&image).unwrap()).unwrap();
                }
                "unreadable" => {
                    fs::remove_file(&od).unwrap();
                    assert!(recover_board(root.path(), BDF, false, signed_commit).is_err());
                    assert!(receipt.exists());
                    fs::write(&od, signed_od(-20, -25)).unwrap();
                }
                _ => {}
            }
            recover_board(root.path(), BDF, false, signed_commit).unwrap();
            let expected = match scenario {
                "foreign clock" => signed_od(-20, 12),
                "replug" | "new boot" => signed_od(-20, -25),
                _ => signed_od(0, -25),
            };
            assert_eq!(fs::read_to_string(od).unwrap(), expected, "{scenario}");
            assert!(!receipt.exists());
        }
    }

    #[test]
    fn shutdown_leaves_time_for_other_engines_when_a_radeon_operation_is_stuck() {
        const CHILD: &str = "PENGUIN_BURNERD_AMD_SHUTDOWN_TEST";
        if std::env::var_os(CHILD).is_some() {
            let _stalled_request = LEASES.lock().unwrap();
            let start = Instant::now();
            shutdown();
            assert!(start.elapsed() >= SHUTDOWN_BUDGET);
            return;
        }
        let mut child = Command::new(std::env::current_exe().unwrap())
            .args(["--exact", "amd_rpc::tests::shutdown_leaves_time_for_other_engines_when_a_radeon_operation_is_stuck"])
            .env(CHILD,"1").spawn().unwrap();
        let limit = Instant::now() + SHUTDOWN_BUDGET + Duration::from_secs(5);
        loop {
            if let Some(status) = child.try_wait().unwrap() {
                assert!(status.success());
                break;
            }
            if Instant::now() >= limit {
                child.kill().unwrap();
                child.wait().unwrap();
                panic!("AMD cleanup blocked service shutdown");
            }
            std::thread::sleep(Duration::from_millis(50));
        }
    }

    #[test]
    fn restart_rejects_an_invalid_original_powerplay_image_before_upload() {
        use amdgpu::references::tests::{fixture, Q2};
        let root = tempfile::tempdir().unwrap();
        let d = root.path().join(BDF);
        fixture(&d);
        let rec = Record::lock(
            &amd_recovery::directory(root.path()),
            BDF,
            &File::open(&d).unwrap(),
        )
        .unwrap();
        let mut trial = Trial::acquire(&d, Q2, None).unwrap();
        trial.record = Some(rec.clone());
        trial.set(&d, Q2, [1; 5], None).unwrap();
        let active = fs::read(d.join("pp_table")).unwrap();
        let mut bad = serde_json::to_value(&trial).unwrap();
        bad["original"][202] = json!((active[202] ^ 1) as u32);
        rec.write("references", bad).unwrap();
        drop(trial);
        drop(rec);
        assert!(recover_board(root.path(), BDF, false, write_voltage).is_err());
        assert_eq!(fs::read(d.join("pp_table")).unwrap(), active);
    }

    #[test]
    fn reject_untrusted_paths_and_incomplete_writes() {
        let valid = json!({"method":"amd_set_offset","pci_bus_id":BDF,
            "offset_mv":-10,"expected_offset_mv":0,"temporary":true});
        for name in ["pci_bus_id", "expected_offset_mv", "temporary", "offset_mv"] {
            let mut bad = valid.clone();
            bad.as_object_mut().unwrap().remove(name);
            assert!(serde_json::from_value::<Request>(bad).is_err());
        }
        let mut bad = valid;
        bad["pid"] = json!(1);
        assert!(serde_json::from_value::<Request>(bad).is_err());
        assert!(device_path(Path::new(DRIVER), "../../etc/passwd").is_err());
    }
}
