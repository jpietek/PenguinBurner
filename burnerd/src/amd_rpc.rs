//! Temporary AMD scan offsets are leased to the authenticated socket peer. The
//! PID comes from SO_PEERCRED and the pidfd remains tied to that same process.
use std::collections::BTreeMap;
use std::fs::File;
use std::os::fd::{AsFd, AsRawFd, OwnedFd};
use std::os::unix::fs::MetadataExt;
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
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

use crate::gpu::amdgpu::references::{References, Trial};

struct Lease {
    references: Option<Trial>,
    pid: i32,
    fd: OwnedFd,
    original: ScanSettings,
    owned: ScanSettings,
    // A failed commit may leave a staged value. Re-stage the original even when live readback matches.
    prior_to_failed_commit: Option<ScanSettings>,
    device_dir: File,
    pending_cap: Option<PendingPowerCap>,
    cleanup_attempts: u32,
    next_cleanup: Option<Instant>,
}

impl Lease {
    fn new(
        stream: &UnixStream,
        pid: i32,
        device_dir: File,
        original: ScanSettings,
        references: Option<Trial>,
    ) -> Result<Self> {
        let fd = getsockopt(stream, PeerPidfd)
            .context("could not bind scan to socket peer lifetime (requires Linux 6.5+)")?;
        Ok(Self {
            fd,
            pid,
            device_dir,
            original,
            owned: original,
            references,
            prior_to_failed_commit: None,
            pending_cap: None,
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
        .any(|c| c.can_set_offset || c.can_test_references)
    {
        let (test_socket, _peer) = UnixStream::pair().map_err(|e| e.to_string())?;
        if getsockopt(&test_socket, PeerPidfd).is_err() {
            for card in &mut cards {
                if card.can_test_references {
                    card.can_test_references = false;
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
    #[serde(rename = "amd_set_references")]
    SetReferences {
        pci_bus_id: String,
        expected_references_q2: References,
        steps_down: [u8; 5],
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

type WriteOffset = fn(&Path, ScanSettings, &mut Option<PendingPowerCap>) -> Result<()>;

fn restore(lease: &mut Lease, lact: bool, write: WriteOffset) -> Result<()> {
    let device = lease.target();
    if let Some(trial) = lease.references.as_mut() {
        return trial.restore(&device, lact);
    }
    let table = amdgpu::read_table(&device)?;
    let current = lease.original.read_owned(&table)?;
    if current == lease.original
        && lease.prior_to_failed_commit.is_none()
        && lease.pending_cap.is_none()
    {
        return Ok(());
    }
    // A staged command or failed commit can expose a mix of old/new fields.
    // Refuse rollback if either field moved independently outside this lease.
    let mut known = [
        Some(lease.original),
        Some(lease.owned),
        lease.prior_to_failed_commit,
    ]
    .into_iter()
    .flatten();
    let is_ours = if lease.prior_to_failed_commit.is_some() {
        known.clone().any(|v| v.offset_mv == current.offset_mv)
            && known
                .clone()
                .any(|v| v.sclk_max_mhz == current.sclk_max_mhz)
            && known
                .clone()
                .any(|v| v.sclk_offset_mhz == current.sclk_offset_mhz)
            && known.any(|v| v.mclk_max_mhz == current.mclk_max_mhz)
    } else {
        current == lease.original || current == lease.owned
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
    if current == lease.original && lease.prior_to_failed_commit.is_none() {
        return amdgpu::restore_cap(&mut lease.pending_cap);
    }
    lease.original.validate(&table)?;
    write(&device, lease.original, &mut lease.pending_cap)
}

pub fn shutdown() {
    loop {
        {
            let mut leases = LEASES.lock().unwrap_or_else(|e| e.into_inner());
            leases.shutting_down = true;
            reap_leases(&mut leases, true, lact_active, amdgpu::change);
            if leases.active.is_empty() {
                return;
            }
        }
        std::thread::sleep(Duration::from_millis(100));
    }
}

const CLEANUP_ATTEMPTS: u32 = 6;
fn reap_leases(leases: &mut Leases, shutdown: bool, lact: fn() -> bool, write: WriteOffset) {
    let now = Instant::now();
    leases.active.retain(|device, lease| {
        if (!shutdown && lease.alive()) || lease.next_cleanup.is_some_and(|time| time > now) {
            return true;
        }
        let Err(error) = restore(lease, lact(), write) else {
            return false;
        };
        // A different owner or an unlinked physical device ends our authority.
        // Firmware table recovery must survive transient read/SMU reset failures.
        let detached = lease.device_dir.metadata().is_ok_and(|m| m.nlink() == 0);
        lease.cleanup_attempts = lease.cleanup_attempts.saturating_add(1);
        let retry = !detached && !error.is::<ControlChanged>()
            && (lease.references.is_some() || lease.cleanup_attempts < CLEANUP_ATTEMPTS);
        if retry {
            let delay = Duration::from_millis(250 * (1 << (lease.cleanup_attempts - 1).min(8)));
            lease.next_cleanup = Some(now + delay);
        }
        let outcome = if retry { "retrying cleanup" } else { "cleanup unresolved; no further writes" };
        crate::logging::error(&format!(
            "AMD scan {}: {outcome} (attempt {}, original settings {:?}, pending original power cap {:?} µW): {error:#}",
            device.display(), lease.cleanup_attempts, lease.original, lease.pending_cap.as_ref().map(|cap| cap.original)
        ));
        retry
    });
}

// The scan owner may exit after its last socket request on a daemon started
// either interactively or by systemd. Only wake this monitor during scans.
fn monitor_leases() {
    loop {
        {
            let mut leases = LEASES.lock().unwrap_or_else(|e| e.into_inner());
            reap_leases(&mut leases, false, lact_active, amdgpu::change);
            if leases.active.is_empty() {
                leases.monitor_running = false;
                return;
            }
        }
        std::thread::sleep(std::time::Duration::from_millis(250));
    }
}

pub fn handle(stream: &UnixStream, value: &Value) -> Result<Value> {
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
    if let Request::SetReferences {
        expected_references_q2,
        steps_down,
        temporary,
        ..
    } = &request
    {
        ensure!(
            *temporary && !lact,
            "Firmware reference trials require exclusive temporary control; stop LACT first"
        );
        ensure!(
            steps_down.iter().all(|step| *step <= 2),
            "Firmware reference steps must each be 0..2"
        );
        let lease = match leases.active.entry(device) {
            std::collections::btree_map::Entry::Occupied(e) => e.into_mut(),
            std::collections::btree_map::Entry::Vacant(e) => {
                ensure!(
                    *steps_down == [0; 5],
                    "Acquire firmware reference trials using zero steps first"
                );
                let dir = File::open(e.key())?;
                let target = PathBuf::from(format!("/proc/self/fd/{}", dir.as_raw_fd()));
                let trial = Trial::acquire(&target, *expected_references_q2)?;
                e.insert(Lease::new(stream, pid, dir, trial.clocks(), Some(trial))?)
            }
        };
        let target = lease.target();
        let trial = lease
            .references
            .as_mut()
            .context("GPU leased for an offset scan")?;
        let refs = match trial.set(&target, *expected_references_q2, *steps_down) {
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
        return Ok(json!({"pci_bus_id":bdf.to_ascii_lowercase(),"references_q2":refs}));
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
        let refs = lease
            .references
            .as_ref()
            .expect("firmware lease")
            .original_references();
        leases.active.remove(&device);
        return Ok(json!({"pci_bus_id":bdf.to_ascii_lowercase(),"references_q2":refs}));
    }
    let settings = match request {
        Request::SetReferences { .. } => unreachable!("handled above"),
        Request::Release { .. } => {
            let lease = leases
                .active
                .get_mut(&device)
                .context("no AMD scan lease")?;
            restore(lease, lact, write)?;
            leases
                .active
                .remove(&device)
                .expect("validated lease")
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
            let initial = leases.active.get(&device).map_or(current, |l| l.original);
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
                    e.insert(Lease::new(stream, pid, new_device, current, None)?)
                }
            };
            ensure!(
                current == lease.owned,
                "AMD offset changed externally; scan must stop"
            );
            ensure!(
                lease.prior_to_failed_commit.is_none(),
                "AMD scan requires rollback before another write"
            );
            if settings != current {
                // A commit can succeed even if readback subsequently fails. Keep
                // the attempted value under the lease until rollback is known.
                lease.owned = settings;
                lease.prior_to_failed_commit = Some(current);
                if let Err(e) = write(&target, settings, &mut lease.pending_cap) {
                    if let Err(cleanup) = restore(lease, lact, write) {
                        return Err(anyhow!(
                            "{e:#}; restoring original offset failed: {cleanup:#}"
                        ));
                    }
                    lease.owned = lease.original;
                    lease.prior_to_failed_commit = None;
                    bail!("AMD offset change failed: {e:#}");
                }
                lease.prior_to_failed_commit = None;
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
    ) -> Result<()> {
        let mv = settings.offset_mv;
        let failures = device.join("remaining-cap-failures");
        let cap = device.join("hwmon/hwmon4/power1_cap");
        amdgpu::change_with(
            device,
            settings,
            pending,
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
        let root = tempfile::tempdir().unwrap();
        let d = root.path().join(BDF);
        let hwmon = d.join("hwmon/hwmon4");
        fs::create_dir_all(&hwmon).unwrap();
        fs::write(d.join("vendor"), "0x1002").unwrap();
        fs::write(d.join("device"), "0x7550").unwrap();
        fs::write(hwmon.join("name"), "amdgpu").unwrap();
        let cap = hwmon.join("power1_cap");
        let (_, peer) = UnixStream::pair().unwrap();
        if matches!(
            getsockopt(&peer, PeerPidfd),
            Err(nix::errno::Errno::ENOPROTOOPT)
        ) {
            return;
        }
        for cleanup in ["release", "death", "exhausted", "external"] {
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
            assert_eq!(
                leases.active[&d].pending_cap.as_ref().unwrap().original,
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
                    if cleanup == "exhausted" {
                        fs::write(d.join("remaining-cap-failures"), "20").unwrap();
                        for _ in 0..CLEANUP_ATTEMPTS {
                            leases.active.get_mut(&d).unwrap().next_cleanup = None;
                            reap_leases(&mut leases, false, || false, unreliable_power_cap);
                        }
                        assert!(leases.active.is_empty());
                        assert_eq!(fs::read_to_string(&cap).unwrap(), "300000000");
                        continue;
                    }
                    fs::write(d.join("remaining-cap-failures"), "1").unwrap();
                    reap_leases(&mut leases, false, || false, unreliable_power_cap);
                    let lease = leases.active.get_mut(&d).unwrap();
                    assert_eq!(lease.cleanup_attempts, 1);
                    assert!(lease.next_cleanup.unwrap() > Instant::now());
                    lease.next_cleanup = None;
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
    ) -> Result<()> {
        let before = amdgpu::read_table(d)?;
        let mut mv = before.offset_mv.unwrap();
        let mut mhz = before.sclk_offset_mhz.unwrap();
        amdgpu::change_with(
            d,
            settings,
            cap,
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
