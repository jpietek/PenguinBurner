//! Verified six-point OverDrive offsets on the kernel's typed compare-and-set interface.
use super::{
    read_table, read_trimmed, restore_cap, CapProtection, ControlChanged, Overdrive,
    PendingPowerCap, FLOOR_MV, OD,
};
use anyhow::{bail, ensure, Context, Result};
use serde::Serialize;
use std::{
    fs,
    io::{self, Write},
    path::Path,
};

pub const NODE: &str = "pp_od_vddgfx_boundaries";
pub type Offsets = [i32; 6];
#[derive(Clone, Copy, Serialize, Debug, PartialEq, Eq)]
pub struct Boundary {
    pub offset_mv: i32,
    pub min_mv: i32,
    pub max_mv: i32,
}
type Rows = [Boundary; 6];

pub fn qualified(id: &str) -> bool {
    matches!(id, "0x744c" | "0x7550")
}

fn parse(text: &str) -> Result<Rows> {
    let mut rows = Vec::new();
    for line in text.lines() {
        let v = line
            .split_whitespace()
            .map(str::parse::<i16>)
            .collect::<std::result::Result<Vec<_>, _>>()?;
        let [idx, val, min, max] = v.as_slice() else {
            bail!("Invalid Radeon boundary row")
        };
        ensure!(
            *idx == rows.len() as i16 && min < max && min <= val && val <= max,
            "Invalid Radeon boundary index, readback or range"
        );
        rows.push(Boundary {
            offset_mv: (*val).into(),
            min_mv: (*min).into(),
            max_mv: (*max).into(),
        });
    }
    rows.try_into()
        .map_err(|_| anyhow::anyhow!("Expected exactly six Radeon boundaries"))
}

fn read(device: &Path) -> Result<Rows> {
    parse(&fs::read_to_string(device.join(NODE))?)
}

#[derive(Clone, Copy, Serialize)]
pub struct Clock {
    pub boundary_core_key: &'static str,
    pub boundary_core_mhz: i32,
    pub boundary_core_min_mhz: i32,
    pub boundary_core_max_mhz: i32,
}

fn clock(id: &str, od: &Overdrive) -> Option<Clock> {
    let (key, value, low, high) = match id {
        "0x744c" => {
            let (low, high) = od.absolute_sclk_range?;
            ("sclk_max_mhz", od.sclk_max_mhz?, low, high)
        }
        "0x7550" => (
            "sclk_offset_mhz",
            od.sclk_offset_mhz?,
            od.sclk_offset_min_mhz?,
            od.sclk_offset_max_mhz?,
        ),
        _ => return None,
    };
    Some(Clock {
        boundary_core_key: key,
        boundary_core_mhz: value,
        boundary_core_min_mhz: low,
        boundary_core_max_mhz: high,
    })
}

#[derive(Default, Serialize)]
pub struct Status {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub voltage_boundaries: Option<Rows>,
    pub can_test_boundaries: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub boundary_reason: Option<String>,
    #[serde(flatten, skip_serializing_if = "Option::is_none")]
    pub clock: Option<Clock>,
    #[serde(skip)]
    node_present: bool,
}

impl Status {
    pub fn restrict_scalar_range(&self, od: &mut Overdrive) {
        if !self.node_present {
            return;
        }
        // The global ladder starts at zero and broadcasts each value to all six boundaries.
        let range = od.min_offset_mv.zip(od.max_offset_mv).and_then(|bounds| {
            let (lo, hi) = self
                .voltage_boundaries?
                .iter()
                .fold(bounds, |(lo, hi), row| {
                    (lo.max(row.min_mv), hi.min(row.max_mv))
                });
            (lo < 0 && hi >= 0).then_some((lo, hi))
        });
        (od.min_offset_mv, od.max_offset_mv) = range.unzip();
        if range.is_none() {
            od.offset_range_source = None;
        }
    }

    pub fn scalar_reason(&self, scalar: Option<i32>) -> Option<&'static str> {
        (self.node_present
            && !self
                .voltage_boundaries
                .is_some_and(|rows| rows.iter().all(|r| Some(r.offset_mv) == scalar)))
        .then_some(
            "The six voltage boundaries differ or cannot be verified; use the six-boundary scan.",
        )
    }
}

pub fn status(device: &Path, id: &str, od: &Overdrive, lact: bool) -> Status {
    if !qualified(id) {
        return Status::default();
    }
    let raw = match fs::read_to_string(device.join(NODE)) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            return Status {
                boundary_reason: Some(format!(
                    "The driver has no {NODE} interface. Six-point calibration requires the optional amdgpu kernel patch, enabled OverDrive and writable firmware boundaries."
                )),
                ..Default::default()
            }
        }
        other => other,
    };
    let mut status = Status {
        node_present: true,
        ..Default::default()
    };
    let probe = || -> Result<(Rows, Option<Clock>)> {
        let rows = parse(&raw?)?;
        Ok((rows, clock(id, od)))
    };
    match probe() {
        Ok((rows, clk)) => {
            status.voltage_boundaries = Some(rows);
            status.clock = clk;
            if lact {
                status.boundary_reason = Some("LACT is managing GPU tuning.".into());
            } else if let Err(e) = fs::OpenOptions::new().write(true).open(device.join(NODE)) {
                status.boundary_reason = Some(e.to_string());
            } else {
                status.can_test_boundaries = true;
            }
        }
        Err(e) => {
            status.boundary_reason = Some(format!("Cannot verify six voltage boundaries: {e}"))
        }
    }
    status
}

fn write_vector(device: &Path, expected: Offsets, target: Offsets) -> Result<()> {
    let mut command = expected
        .into_iter()
        .chain(target)
        .map(|v| v.to_string())
        .collect::<Vec<_>>()
        .join(" ");
    command.push('\n');
    let n = fs::OpenOptions::new()
        .write(true)
        .open(device.join(NODE))?
        .write(command.as_bytes())?;
    ensure!(n == command.len(), "Short Radeon boundary CAS write");
    Ok(())
}

fn write_clock(device: &Path, clock: Clock, target: i32) -> Result<()> {
    let path = device.join(OD);
    let command = if clock.boundary_core_key == "sclk_offset_mhz" {
        format!("s {target}\n")
    } else {
        format!("s 1 {target}\n")
    };
    fs::write(&path, command)?;
    fs::write(path, "c\n").context("committing Radeon boundary core clock")
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct State {
    pub offsets: Offsets,
    pub core: Option<i32>,
}

type VectorWriter = fn(&Path, Offsets, Offsets) -> Result<()>;
type ClockWriter = fn(&Path, Clock, i32) -> Result<()>;
fn vector_writer() -> VectorWriter {
    write_vector
}
fn clock_writer() -> ClockWriter {
    write_clock
}

#[derive(serde::Serialize, serde::Deserialize)]
pub struct Trial {
    #[serde(skip)]
    pub(crate) record: Option<std::sync::Arc<crate::amd_recovery::Record>>,
    id: String,
    pub original: State,
    pub(crate) owned: State,
    previous_vector: Option<Offsets>,
    previous_core: Option<i32>,
    pending_cap: Option<PendingPowerCap>,
    pub scalar: bool,
    #[serde(skip, default = "vector_writer")]
    vector_writer: VectorWriter,
    #[serde(skip, default = "clock_writer")]
    clock_writer: ClockWriter,
}

impl Trial {
    fn checkpoint(&self) -> Result<()> {
        if let Some(record) = &self.record {
            record.write("boundaries", self)?;
        }
        Ok(())
    }

    pub(crate) fn rebind_cap(&mut self, device: &Path) {
        if let Some(cap) = &mut self.pending_cap {
            cap.rebind(device);
        }
    }

    pub fn acquire(device: &Path, expected: State, scalar: bool) -> Result<Self> {
        let id = read_trimmed(&device.join("device"))?;
        ensure!(
            qualified(&id),
            "Six-boundary trials require Navi31 or Navi48"
        );
        ensure!(
            read(device)?.map(|r| r.offset_mv) == expected.offsets,
            "Stale starting boundary offsets"
        );
        fs::OpenOptions::new().write(true).open(device.join(NODE))?;
        if let Some(mhz) = expected.core {
            let clk =
                clock(&id, &read_table(device)?).context("Qualified core range is unavailable")?;
            ensure!(
                mhz == clk.boundary_core_mhz,
                "Stale starting boundary core clock"
            );
        }
        Ok(Self {
            record: None,
            id,
            original: expected,
            owned: expected,
            previous_vector: None,
            previous_core: None,
            pending_cap: None,
            scalar,
            vector_writer: write_vector,
            clock_writer: write_clock,
        })
    }

    fn inspect(&self, device: &Path) -> Result<(Rows, Option<Clock>)> {
        let rows = read(device)?;
        let current = rows.map(|r| r.offset_mv);
        if current != self.owned.offsets && self.previous_vector != Some(current) {
            return Err(ControlChanged("Radeon boundary vector changed externally").into());
        }
        let clk = if self.original.core.is_some() {
            let clk = clock(&self.id, &read_table(device)?)
                .context("Radeon boundary core clock cannot be verified")?;
            if self.owned.core != Some(clk.boundary_core_mhz)
                && self.previous_core != Some(clk.boundary_core_mhz)
            {
                return Err(ControlChanged("Radeon boundary core clock changed externally").into());
            }
            Some(clk)
        } else {
            None
        };
        Ok((rows, clk))
    }

    pub fn core_key(&self) -> &'static str {
        if self.id == "0x7550" {
            "sclk_offset_mhz"
        } else {
            "sclk_max_mhz"
        }
    }
    pub fn pending(&self) -> bool {
        self.previous_vector.is_some() || self.previous_core.is_some() || self.pending_cap.is_some()
    }
    pub fn set(&mut self, device: &Path, expected: State, target: State) -> Result<()> {
        ensure!(
            !self.pending(),
            "Release the incomplete boundary trial first"
        );
        ensure!(
            expected == self.owned && expected.core.is_some() == target.core.is_some(),
            "Stale or incomplete boundary trial settings"
        );
        self.apply(device, target, false)
    }

    fn apply(&mut self, device: &Path, target: State, restoring: bool) -> Result<()> {
        let mut protection = CapProtection::new(restoring);
        let (rows, clk) = self.inspect(device)?;
        for (i, r) in rows.iter().enumerate() {
            // The software floor matches the scalar path; a deeper starting
            // offset set by its owner can still be restored exactly.
            let floor = FLOOR_MV.min(self.original.offsets[i]);
            ensure!(
                (r.min_mv..=r.max_mv).contains(&target.offsets[i])
                    && (floor..=self.original.offsets[i].max(0)).contains(&target.offsets[i]),
                "Boundary {i} target is outside the trial range"
            );
        }
        if let (Some(c), Some(t), Some(base)) = (clk, target.core, self.original.core) {
            ensure!(
                (base..=c.boundary_core_max_mhz).contains(&t),
                "Boundary trial core clock outside starting and driver bounds"
            );
        }
        // Lower the clock before relaxing voltage; raise it only after the vector is verified.
        if let (Some(c), Some(t)) = (clk, target.core) {
            if t <= c.boundary_core_mhz
                && (t != c.boundary_core_mhz || self.previous_core.is_some())
            {
                self.commit_clock(device, c, t, &mut protection)?;
            }
        }
        let current = rows.map(|r| r.offset_mv);
        if target.offsets != current || self.previous_vector.is_some() {
            let had_cap = self.pending_cap.is_some();
            protection.prepare(device, &mut self.pending_cap, |path, v| {
                fs::write(path, v.to_string())
            })?;
            let previous = (self.previous_vector, self.owned.offsets);
            self.previous_vector = Some(current);
            self.owned.offsets = target.offsets;
            self.checkpoint()?;
            let sent = (self.vector_writer)(device, current, target.offsets);
            let refused = sent
                .as_ref()
                .err()
                .and_then(|e| e.downcast_ref::<io::Error>())
                .and_then(io::Error::raw_os_error)
                .is_some_and(|v| v == libc::EAGAIN || v == libc::EBUSY);
            // Trust a refusal only when the firmware still holds the old vector;
            // otherwise keep ownership of both vectors so restore can finish.
            if refused && read(device).is_ok_and(|rows| rows.map(|r| r.offset_mv) == current) {
                (self.previous_vector, self.owned.offsets) = previous;
                if !had_cap {
                    self.pending_cap = None;
                }
                self.checkpoint()?;
                return sent;
            }
            protection.after_commit(&mut self.pending_cap, |path, v| {
                fs::write(path, v.to_string())
            })?;
            sent?;
            ensure!(
                read(device)?.map(|r| r.offset_mv) == target.offsets,
                "Radeon boundary CAS readback mismatch"
            );
            self.previous_vector = None;
            self.checkpoint()?;
        }
        if let (Some(c), Some(t)) = (clk, target.core) {
            if t > c.boundary_core_mhz {
                self.commit_clock(device, c, t, &mut protection)?;
            }
        }
        let (after, c) = self.inspect(device)?;
        ensure!(
            after.map(|r| r.offset_mv) == target.offsets
                && c.map(|clk| clk.boundary_core_mhz) == target.core,
            "Radeon boundary settings did not read back"
        );
        protection.finish()
    }

    fn commit_clock(
        &mut self,
        device: &Path,
        c: Clock,
        target: i32,
        protection: &mut CapProtection,
    ) -> Result<()> {
        let (rows, _) = self.inspect(device)?;
        if self.previous_core.is_none() {
            // A no-change typed CAS checks for pending OD edits without uploading a curve.
            // A failed clock stage of our own must instead be overwritten during recovery.
            let live = rows.map(|r| r.offset_mv);
            (self.vector_writer)(device, live, live)?;
        }
        self.previous_core = Some(c.boundary_core_mhz);
        self.owned.core = Some(target);
        protection.prepare(device, &mut self.pending_cap, |path, v| {
            fs::write(path, v.to_string())
        })?;
        self.checkpoint()?;
        let clock_result = (self.clock_writer)(device, c, target);
        protection.after_commit(&mut self.pending_cap, |path, v| {
            fs::write(path, v.to_string())
        })?;
        clock_result?;
        let (_, after) = self.inspect(device)?;
        ensure!(
            after.is_some_and(|clk| clk.boundary_core_mhz == target),
            "Radeon boundary clock readback mismatch"
        );
        self.previous_core = None;
        self.checkpoint()
    }

    pub fn restore(&mut self, device: &Path, lact: bool) -> Result<()> {
        self.inspect(device)?;
        if self.owned == self.original && !self.pending() {
            return Ok(());
        }
        if lact {
            return Err(ControlChanged("LACT took control of the Radeon boundary trial").into());
        }
        if self.owned == self.original
            && self.previous_vector.is_none()
            && self.previous_core.is_none()
        {
            return restore_cap(&mut self.pending_cap);
        }
        self.apply(device, self.original, true)
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    pub const STOCK: Offsets = [0, -1, -2, -3, -4, -5];
    pub fn render(values: Offsets) -> String {
        values
            .iter()
            .enumerate()
            .map(|(i, v)| format!("{i} {v} -120 0\n"))
            .collect()
    }
    pub fn fixture(path: &Path, id: &str) -> Result<()> {
        fs::create_dir_all(path)?;
        fs::write(path.join("vendor"), "0x1002")?;
        fs::write(path.join("device"), id)?;
        fs::write(path.join("revision"), "0xc0")?;
        fs::write(path.join(NODE), render(STOCK))?;
        let od = if id == "0x744c" {
            "OD_SCLK:\n0: 500Mhz\n1: 2500Mhz\nOD_RANGE:\nSCLK: 500Mhz 3000Mhz\n"
        } else {
            "OD_SCLK_OFFSET:\n-25Mhz\nOD_RANGE:\nSCLK_OFFSET: -500Mhz 1000Mhz\n"
        };
        fs::write(
            path.join(OD),
            format!("{od}VDDGFX_OFFSET: -150mV 0mV\nOD_VDDGFX_OFFSET:\n0mV\n"),
        )?;
        Ok(())
    }
    pub fn emulate(trial: &mut Trial) {
        trial.vector_writer = |d, cur, new| {
            ensure!(read(d)?.map(|r| r.offset_mv) == cur, "Stale test vector");
            fs::write(d.join(NODE), render(new))?;
            Ok(())
        };
        trial.clock_writer = |d, clk, target| {
            let od = fs::read_to_string(d.join(OD))?;
            let old = clk.boundary_core_mhz;
            fs::write(
                d.join(OD),
                od.replacen(&format!("{old}Mhz"), &format!("{target}Mhz"), 1),
            )?;
            Ok(())
        };
    }

    #[test]
    fn exact_six_signed_rows_and_one_sysfs_command() {
        let d = tempfile::tempdir().unwrap();
        fixture(d.path(), "0x7550").unwrap();
        for bad in [
            render(STOCK).replacen("0 0", "1 0", 1),
            render(STOCK).replace(" -120 0", " -3 0"),
            render(STOCK) + "6 0 -99 0\n",
            "".into(),
        ] {
            assert!(parse(&bad).is_err());
        }
        let vals = [-10, -9, -8, -7, -6, -5];
        fs::write(d.path().join(NODE), "").unwrap();
        write_vector(d.path(), STOCK, vals).unwrap();
        assert_eq!(
            fs::read_to_string(d.path().join(NODE)).unwrap(),
            "0 -1 -2 -3 -4 -5 -10 -9 -8 -7 -6 -5\n"
        );
    }

    #[test]
    fn both_clock_dialects_apply_and_restore_a_shaped_curve() {
        for (id, original, key) in [
            ("0x744c", 2500, "sclk_max_mhz"),
            ("0x7550", -25, "sclk_offset_mhz"),
        ] {
            let tmp = tempfile::tempdir().unwrap();
            let d = tmp.path();
            fixture(d, id).unwrap();
            let od = read_table(d).unwrap();
            let capability = status(d, id, &od, false);
            assert!(capability.can_test_boundaries && capability.scalar_reason(Some(0)).is_some());
            assert_eq!(capability.clock.unwrap().boundary_core_key, key);
            let start = State {
                offsets: STOCK,
                core: Some(original),
            };
            let target = State {
                offsets: [-5, -10, -20, -25, -30, -40],
                core: Some(original + 25),
            };
            let mut t = Trial::acquire(d, start, false).unwrap();
            emulate(&mut t);
            assert!(t
                .set(
                    d,
                    start,
                    State {
                        offsets: [-121; 6],
                        ..target
                    }
                )
                .is_err());
            t.set(d, start, target).unwrap();
            assert!(t.set(d, start, start).is_err());
            assert!(t.restore(d, true).unwrap_err().is::<ControlChanged>());
            let external = [-1, -1, -1, -1, -1, -1];
            fs::write(d.join(NODE), render(external)).unwrap();
            assert!(t.restore(d, false).unwrap_err().is::<ControlChanged>());
            assert_eq!(read(d).unwrap().map(|r| r.offset_mv), external);
            fs::write(d.join(NODE), render(target.offsets)).unwrap();
            t.restore(d, false).unwrap();
            assert_eq!(read(d).unwrap().map(|r| r.offset_mv), STOCK);
            assert_eq!(
                clock(id, &read_table(d).unwrap())
                    .unwrap()
                    .boundary_core_mhz,
                original
            );
            assert!(!status(d, id, &od, true).can_test_boundaries);
        }
    }

    #[test]
    fn foreign_staged_od_blocks_clock_and_own_failed_stage_is_restored() {
        let tmp = tempfile::tempdir().unwrap();
        let d = tmp.path();
        fixture(d, "0x7550").unwrap();
        let start = State {
            offsets: STOCK,
            core: Some(-25),
        };
        let next = State {
            core: Some(0),
            ..start
        };
        let mut trial = Trial::acquire(d, start, false).unwrap();
        emulate(&mut trial);
        trial.vector_writer = |_, _, _| Err(io::Error::from_raw_os_error(libc::EBUSY).into());
        assert!(trial.set(d, start, next).is_err());
        assert!(!trial.pending());
        assert_eq!(read_table(d).unwrap().sclk_offset_mhz, Some(-25));
        emulate(&mut trial);
        trial.clock_writer = |d, _, new| {
            fs::write(d.join("staged_core"), new.to_string())?;
            bail!("OD commit failed after staging clock")
        };
        assert!(trial.set(d, start, next).is_err());
        assert!(trial.pending());
        assert_eq!(read_table(d).unwrap().sclk_offset_mhz, Some(-25));
        // Our pending OD edit blocks a new CAS but cannot be left for another writer.
        trial.vector_writer = |_, _, _| Err(io::Error::from_raw_os_error(libc::EBUSY).into());
        trial.clock_writer = |d, _, new| {
            fs::write(d.join("staged_core"), new.to_string())?;
            Ok(())
        };
        trial.restore(d, false).unwrap();
        assert_eq!(fs::read_to_string(d.join("staged_core")).unwrap(), "-25");
        assert!(!trial.pending());
    }

    #[test]
    fn boundary_targets_stop_at_the_software_floor_but_restore_a_deeper_start() {
        fn wide(values: Offsets) -> String {
            values
                .iter()
                .enumerate()
                .map(|(i, v)| format!("{i} {v} -200 0\n"))
                .collect()
        }
        for (start, deepest, too_deep) in [(STOCK, -150, -151), ([-180; 6], -180, -181)] {
            let tmp = tempfile::tempdir().unwrap();
            let d = tmp.path();
            fixture(d, "0x7550").unwrap();
            fs::write(d.join(NODE), wide(start)).unwrap();
            let start = State {
                offsets: start,
                core: None,
            };
            let mut t = Trial::acquire(d, start, false).unwrap();
            t.vector_writer = |d, cur, new| {
                ensure!(read(d)?.map(|r| r.offset_mv) == cur, "Stale test vector");
                fs::write(d.join(NODE), wide(new))?;
                Ok(())
            };
            let target = |offset| State {
                offsets: [offset; 6],
                core: None,
            };
            assert!(t.set(d, start, target(too_deep)).is_err());
            assert_eq!(read(d).unwrap().map(|r| r.offset_mv), start.offsets);
            t.set(d, start, target(deepest)).unwrap();
            t.set(d, target(deepest), target(deepest + 10)).unwrap();
            // Restore runs from a changed vector in both cases.
            t.restore(d, false).unwrap();
            assert_eq!(read(d).unwrap().map(|r| r.offset_mv), start.offsets);
        }
    }

    #[test]
    fn refusal_after_the_firmware_changed_keeps_ownership_for_restore() {
        let tmp = tempfile::tempdir().unwrap();
        let d = tmp.path();
        fixture(d, "0x7550").unwrap();
        let start = State {
            offsets: STOCK,
            core: None,
        };
        let mut t = Trial::acquire(d, start, false).unwrap();
        // An older patch could report EBUSY from the download after a completed upload.
        t.vector_writer = |d, _, new| {
            fs::write(d.join(NODE), render(new))?;
            Err(io::Error::from_raw_os_error(libc::EBUSY).into())
        };
        let target = State {
            offsets: [-15; 6],
            core: None,
        };
        assert!(t.set(d, start, target).is_err());
        assert!(t.pending());
        emulate(&mut t);
        t.restore(d, false).unwrap();
        assert_eq!(read(d).unwrap().map(|r| r.offset_mv), STOCK);
        assert!(!t.pending());
    }

    #[test]
    fn failure_after_firmware_write_restores_exact_vector_and_power_cap() {
        let tmp = tempfile::tempdir().unwrap();
        let d = tmp.path();
        fixture(d, "0x7550").unwrap();
        let hw = d.join("hwmon/hwmon0");
        fs::create_dir_all(&hw).unwrap();
        for (name, value) in [
            ("name", "amdgpu"),
            ("power1_cap", "210000000"),
            ("power1_cap_default", "260000000"),
        ] {
            fs::write(hw.join(name), value).unwrap();
        }
        let start = State {
            offsets: STOCK,
            core: None,
        };
        let mut t = Trial::acquire(d, start, false).unwrap();
        t.vector_writer = |d, _, new| {
            fs::write(d.join(NODE), render(new))?;
            fs::write(d.join("hwmon/hwmon0/power1_cap"), "260000000")?;
            bail!("injected post-commit readback failure")
        };
        assert!(t
            .set(
                d,
                start,
                State {
                    offsets: [-15; 6],
                    core: None
                }
            )
            .is_err());
        assert!(t.pending());
        assert_eq!(
            fs::read_to_string(hw.join("power1_cap")).unwrap(),
            "210000000"
        );
        emulate(&mut t);
        t.restore(d, false).unwrap();
        assert_eq!(read(d).unwrap().map(|r| r.offset_mv), STOCK);
        assert!(!t.pending());
    }

    #[test]
    fn cap_conflicts_cannot_strand_an_owned_clock_and_curve() {
        for observed in ["175000000", "unreadable"] {
            let tmp = tempfile::tempdir().unwrap();
            let d = tmp.path();
            fixture(d, "0x7550").unwrap();
            let start = State {
                offsets: STOCK,
                core: Some(-25),
            };
            let mut t = Trial::acquire(d, start, false).unwrap();
            emulate(&mut t);
            t.set(
                d,
                start,
                State {
                    offsets: [-15; 6],
                    core: Some(0),
                },
            )
            .unwrap();
            let hw = d.join("hwmon/hwmon0");
            let cap = hw.join("power1_cap");
            fs::create_dir_all(&hw).unwrap();
            fs::write(hw.join("name"), "amdgpu").unwrap();
            fs::write(hw.join("power1_cap_default"), "260000000").unwrap();
            fs::write(&cap, observed).unwrap();
            t.pending_cap = super::super::pending_power_cap(Some((cap.clone(), 210000000)));
            if observed != "unreadable" {
                t.vector_writer = |d, expected, target| {
                    ensure!(read(d)?.map(|r| r.offset_mv) == expected, "stale vector");
                    if expected != target {
                        fs::write(d.join(NODE), render(target))?;
                        fs::write(d.join("hwmon/hwmon0/power1_cap"), "260000000")?;
                    }
                    Ok(())
                };
            }
            let error = t.restore(d, false).unwrap_err();
            assert_eq!(error.is::<ControlChanged>(), observed != "unreadable");
            assert_eq!(read(d).unwrap().map(|r| r.offset_mv), STOCK);
            assert_eq!(read_table(d).unwrap().sclk_offset_mhz, Some(-25));
            assert_eq!(fs::read_to_string(cap).unwrap(), observed);
        }
    }
}
