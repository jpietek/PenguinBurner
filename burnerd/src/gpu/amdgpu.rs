//! Linux amdgpu OverDrive. Voltage-offset handling and the RDNA4 power-cap
//! workaround are adapted from Eugene Flanagin's GPL Tux Burner v0.99.
//! https://github.com/eugenesflanagin-spec/tux-burner/tree/v0.99/work/burnerd/src/gpu

use serde::Serialize;
use std::fs;
use std::io;
use std::path::{Path, PathBuf};

pub const DRIVER: &str = "/sys/bus/pci/drivers/amdgpu";
const OD: &str = "pp_od_clk_voltage";
const FLOOR_MV: i32 = -150;
const RX_6600_XT: &str = "AMD Radeon RX 6600 XT";
const RX_6600: &str = "AMD Radeon RX 6600";
pub(crate) const LACT_REASON: &str =
    "LACT is managing GPU tuning. Stop it with: sudo systemctl stop lactd";
const OVERDRIVE_OFF: &str = concat!(
    "The driver does not expose a readable OD_VDDGFX_OFFSET. ",
    "Enable OverDrive with the kernel parameter amdgpu.ppfeaturemask=0xffffffff and reboot."
);

#[derive(Debug, Default, Serialize)]
pub struct Overdrive {
    pub offset_mv: Option<i32>,
    pub min_offset_mv: Option<i32>,
    pub max_offset_mv: Option<i32>,
    pub offset_range_source: Option<&'static str>,
    pub sclk_offset_mhz: Option<i32>,
    pub sclk_offset_min_mhz: Option<i32>,
    pub sclk_offset_max_mhz: Option<i32>,
    pub sclk_min_mhz: Option<i32>,
    pub sclk_max_mhz: Option<i32>,
    pub sclk_limit_max_mhz: Option<i32>,
    #[serde(skip)]
    absolute_sclk_range: Option<(i32, i32)>,
    pub mclk_max_mhz: Option<i32>,
    pub mclk_limit_max_mhz: Option<i32>,
}

fn quantity(value: &str, suffix: &str) -> Option<i32> {
    let value = value.trim().to_ascii_lowercase();
    value.strip_suffix(suffix)?.trim().parse().ok()
}

fn range(values: &str, unit: &str) -> Option<(i32, i32)> {
    let mut parts = values.split_whitespace();
    let lo = quantity(parts.next()?, unit)?;
    let hi = quantity(parts.next()?, unit)?;
    parts.next().is_none().then_some((lo, hi))
}

impl Overdrive {
    fn parse(text: &str, model: Option<&str>) -> Self {
        let navi23_desktop = model.is_some();
        let mut result = Self::default();
        let mut section = "";
        let mut saw_voltage_range = false;
        let mut memory_ranges = Vec::new();
        let mut clock_range = None;
        let mut saw_clock_range = false;
        let mut absolute_section = false;
        let mut offset_sections = 0;
        let mut offset_values = Vec::new();
        let mut offset_ranges = Vec::new();
        let clean = text.trim_end_matches('\0').replace('\0', "");
        for raw in clean.lines() {
            let line = raw.trim();
            if let Some(header) = line.strip_suffix(':').filter(|h| h.starts_with("OD_")) {
                section = header;
                absolute_section |= header == "OD_SCLK";
                offset_sections += usize::from(header == "OD_SCLK_OFFSET");
                continue;
            }
            if line.is_empty() {
                continue;
            }
            match section {
                "OD_VDDGFX_OFFSET" => result.offset_mv = quantity(line, "mv"),
                "OD_SCLK_OFFSET" => offset_values.push(quantity(line, "mhz")),
                "OD_SCLK" => match line.split_once(':') {
                    Some(("0", value)) => result.sclk_min_mhz = quantity(value, "mhz"),
                    Some(("1", value)) => result.sclk_max_mhz = quantity(value, "mhz"),
                    _ => {}
                },
                "OD_MCLK" => {
                    if let Some(("1", value)) = line.split_once(':') {
                        result.mclk_max_mhz = quantity(value, "mhz");
                    }
                }
                "OD_RANGE" => {
                    if line.starts_with("SCLK_OFFSET") {
                        offset_ranges.push(
                            line.strip_prefix("SCLK_OFFSET:")
                                .and_then(|bounds| range(bounds, "mhz")),
                        );
                    }
                    if let Some(values) = line.strip_prefix("MCLK:") {
                        memory_ranges.push(range(values, "mhz"));
                    }
                    if let Some(values) = line.strip_prefix("SCLK:") {
                        clock_range = range(values, "mhz")
                            .filter(|(lo, hi)| !saw_clock_range && *lo > 0 && lo <= hi);
                        saw_clock_range = true;
                    }
                    if line.starts_with("VDDGFX_OFFSET") {
                        let bounds = line
                            .strip_prefix("VDDGFX_OFFSET:")
                            .and_then(|v| range(v, "mv"));
                        if let Some((lo, _)) =
                            bounds.filter(|(lo, hi)| !saw_voltage_range && *lo < 0 && *hi >= 0)
                        {
                            result.min_offset_mv = Some(lo.max(FLOOR_MV));
                            result.max_offset_mv = Some(0);
                            result.offset_range_source = Some("driver");
                        } else {
                            result.min_offset_mv = None;
                            result.max_offset_mv = None;
                            result.offset_range_source = None;
                        }
                        saw_voltage_range = true;
                    }
                }
                _ => {}
            }
        }
        // SMU14 reports GfxclkFoffset as one signed value, with its own limits.
        // An absolute clock header/range makes the write dialect ambiguous.
        if let (1, [Some(current)]) = (offset_sections, offset_values.as_slice()) {
            result.sclk_offset_mhz = Some(*current);
            if let [Some((lo, hi))] = offset_ranges.as_slice() {
                if !navi23_desktop
                    && !absolute_section
                    && !saw_clock_range
                    && lo < hi
                    && (lo..=hi).contains(&current)
                    && i16::try_from(*lo).is_ok()
                    && i16::try_from(*hi).is_ok()
                {
                    result.sclk_offset_min_mhz = Some(*lo);
                    result.sclk_offset_max_mhz = Some(*hi);
                }
            }
        }
        if absolute_section && offset_sections == 0 && offset_ranges.is_empty() {
            if let (Some((lo, hi)), Some(min), Some(max)) =
                (clock_range, result.sclk_min_mhz, result.sclk_max_mhz)
            {
                if lo <= min && min <= max && max <= hi {
                    result.absolute_sclk_range = Some((lo, hi));
                }
            }
        }
        // Navi 23's sienna_cichlid driver prints only clock bounds in OD_RANGE,
        // even when its signed global voltage-offset setter is implemented.
        // The desktop models have separate experimental software cutoffs.
        if let (true, Some((lo, hi)), Some(min), Some(max)) = (
            navi23_desktop,
            clock_range,
            result.sclk_min_mhz,
            result.sclk_max_mhz,
        ) {
            if lo <= min
                && min <= max
                && max <= hi
                && offset_sections == 0
                && offset_ranges.is_empty()
            {
                result.sclk_limit_max_mhz = Some(hi);
                if let ([Some((lo, hi))], Some(current)) =
                    (memory_ranges.as_slice(), result.mclk_max_mhz)
                {
                    if *lo > 0 && (*lo..=*hi).contains(&current) {
                        result.mclk_limit_max_mhz = Some(*hi);
                    }
                }
                if !saw_voltage_range && result.offset_mv.is_some() {
                    result.min_offset_mv = Some(if model == Some(RX_6600_XT) { -110 } else { -30 });
                    result.max_offset_mv = Some(0);
                    result.offset_range_source = Some("navi23-experimental");
                }
            }
        }
        result
    }

    pub fn permits(&self, mv: i32) -> bool {
        self.min_offset_mv
            .zip(self.max_offset_mv)
            .is_some_and(|(lo, hi)| (lo..=hi).contains(&mv))
    }

    pub fn reason(&self) -> Option<&'static str> {
        match self.offset_mv {
            None => Some(OVERDRIVE_OFF),
            Some(_) if self.min_offset_mv.is_none() => {
                Some("The driver does not advertise a usable VDDGFX_OFFSET range.")
            }
            Some(value) if !self.permits(value) => {
                Some("The current voltage offset is outside the recoverable scan range.")
            }
            Some(_) => None,
        }
    }
}

// libdrm data/amdgpu.ids maps the shared Navi 23 device ID by PCI revision.
// Lower-case hexadecimal values are the kernel's PCI sysfs representation.
fn experimental_model(device_id: &str, revision: Option<&str>) -> Option<&'static str> {
    match (device_id, revision) {
        ("0x73ff", Some("0xc1")) => Some(RX_6600_XT),
        ("0x73ff", Some("0xc7")) => Some(RX_6600),
        _ => None,
    }
}

pub fn valid_bdf(bdf: &str) -> bool {
    let b = bdf.as_bytes();
    b.len() == 12
        && b[4] == b':'
        && b[7] == b':'
        && b[10] == b'.'
        && b[11] <= b'7'
        && b[8] <= b'1'
        && b.iter()
            .enumerate()
            .all(|(i, ch)| matches!(i, 4 | 7 | 10) || ch.is_ascii_hexdigit())
}

fn read_trimmed(path: &Path) -> io::Result<String> {
    Ok(fs::read_to_string(path)?
        .trim_matches(|c: char| c == '\0' || c.is_whitespace())
        .to_owned())
}

#[path = "amdgpu_boundaries.rs"]
pub mod boundaries;

#[path = "amdgpu_references.rs"]
pub mod references;

fn navi23_reference_mv(table: &[u8]) -> Option<[f32; 5]> {
    references::decode(table).map(|refs| refs.map(|q2| f32::from(q2) / 4.0))
}

#[derive(Serialize)]
pub struct Card {
    pub pci_bus_id: String,
    pub device_id: String,
    pub board_id: String,
    pub device_revision: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub vbios_version: Option<String>,
    pub name: String,
    #[serde(flatten)]
    pub od: Overdrive,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub calibration_references_mv: Option<[f32; 5]>,
    #[serde(flatten)]
    pub boundaries: boundaries::Status,
    pub can_set_offset: bool,
    pub can_test_references: bool,
    pub can_test_reference_clocks: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reference_reason: Option<String>,
    pub reason: Option<&'static str>,
}

fn board_id(device: &Path, id: &str, revision: Option<&str>) -> String {
    let component = |key| read_trimmed(&device.join(key)).unwrap_or_else(|_| "unknown".into());
    let mut board = format!(
        "1002/{}/{}/{}/{}",
        id,
        component("subsystem_vendor"),
        component("subsystem_device"),
        revision.unwrap_or("unknown")
    );
    if let Ok(unique) = read_trimmed(&device.join("unique_id")) {
        if let Ok(value) = u64::from_str_radix(unique.trim_start_matches("0x"), 16) {
            if value != 0 && value != u64::MAX {
                board.push_str(&format!("/{value:016x}"));
            }
        }
    }
    board
}

pub fn cards(driver: &Path, lact: bool) -> io::Result<Vec<Card>> {
    let entries = match fs::read_dir(driver) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(vec![]),
        other => other?,
    };
    let mut cards = Vec::new();
    for entry in entries {
        let entry = entry?;
        let bdf = entry.file_name().to_string_lossy().into_owned();
        if !valid_bdf(&bdf) {
            continue;
        }
        let device = entry.path();
        if read_trimmed(&device.join("vendor")).as_deref().ok() != Some("0x1002") {
            continue;
        }
        let device_id = read_trimmed(&device.join("device"))?;
        let device_revision = read_trimmed(&device.join("revision")).ok();
        let model = experimental_model(&device_id, device_revision.as_deref());
        let name = read_trimmed(&device.join("product_name"))
            .ok()
            .filter(|s| !s.is_empty())
            .or_else(|| model.map(str::to_owned))
            .unwrap_or_else(|| format!("AMD Radeon {device_id}"));
        let mut od = fs::read_to_string(device.join(OD))
            .map(|text| Overdrive::parse(&text, model))
            .unwrap_or_default();
        let boundaries = boundaries::status(&device, &device_id, &od, lact);
        boundaries.restrict_scalar_range(&mut od);
        let reason = if lact {
            Some(LACT_REASON)
        } else {
            boundaries
                .scalar_reason(od.offset_mv)
                .or_else(|| od.reason())
        };
        let calibration_references_mv = if model == Some(RX_6600_XT) {
            fs::read(device.join("pp_table"))
                .ok()
                .and_then(|table| navi23_reference_mv(&table))
        } else {
            None
        };
        let reference_reason = calibration_references_mv.and_then(|_| {
            if lact {
                return Some(LACT_REASON.to_owned());
            }
            references::Controls::check_start(&device)
                .err()
                .map(|e| format!("{e:#}"))
        });
        let can_test_references = calibration_references_mv.is_some() && reference_reason.is_none();
        cards.push(Card {
            boundaries,
            can_test_references,
            can_test_reference_clocks: can_test_references
                && od
                    .sclk_max_mhz
                    .zip(od.sclk_limit_max_mhz)
                    .is_some_and(|(current, max)| current < max),
            reference_reason,
            calibration_references_mv,
            pci_bus_id: bdf,
            board_id: board_id(&device, &device_id, device_revision.as_deref()),
            device_id,
            device_revision,
            vbios_version: read_trimmed(&device.join("vbios_version"))
                .ok()
                .filter(|v| !v.is_empty()),
            name,
            od,
            can_set_offset: reason.is_none(),
            reason,
        });
    }
    cards.sort_by(|a, b| a.pci_bus_id.cmp(&b.pci_bus_id));
    Ok(cards)
}

pub fn device_id(device: &Path) -> io::Result<String> {
    read_trimmed(&device.join("device"))
}

pub fn read_table(device: &Path) -> io::Result<Overdrive> {
    Ok(Overdrive::parse(
        &fs::read_to_string(device.join(OD))?,
        experimental_model(
            &read_trimmed(&device.join("device"))?,
            read_trimmed(&device.join("revision")).ok().as_deref(),
        ),
    ))
}

fn power_cap(device: &Path) -> io::Result<Option<(PathBuf, u64)>> {
    let entries = match fs::read_dir(device.join("hwmon")) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
        other => other?,
    };
    for entry in entries {
        let hwmon = entry?.path();
        if read_trimmed(&hwmon.join("name")).as_deref().ok() != Some("amdgpu") {
            continue;
        }
        let cap = hwmon.join("power1_cap");
        match read_trimmed(&cap) {
            Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
            value => return Ok(Some((cap, value?.parse().map_err(io::Error::other)?))),
        }
    }
    Ok(None)
}

/// The same pinned hwmon attribute and original cap must survive errors
/// between a firmware commit and the verified restoration of its power cap.
#[derive(Debug, Clone, serde::Serialize, serde::Deserialize)]
pub struct PendingPowerCap {
    #[serde(skip)]
    path: PathBuf,
    pub original: u64,
    firmware_cap: Option<u64>,
}

impl PendingPowerCap {
    pub fn capture(device: &Path) -> io::Result<Option<Self>> {
        Ok(pending_power_cap(power_cap(device)?))
    }

    pub fn adopt_external_value(&mut self) -> io::Result<bool> {
        let current = read_trimmed(&self.path)?
            .parse::<u64>()
            .map_err(io::Error::other)?;
        if current == self.original || Some(current) == self.firmware_cap {
            return Ok(false);
        }
        self.original = current;
        Ok(true)
    }

    pub fn rebind(&mut self, device: &Path) {
        // Old process fd numbers have no meaning after restart. Resolve only
        // through the freshly pinned board. A missing monitor remains unreadable.
        self.path = fs::read_dir(device.join("hwmon"))
            .ok()
            .into_iter()
            .flatten()
            .filter_map(Result::ok)
            .map(|entry| entry.path())
            .find(|path| read_trimmed(&path.join("name")).ok().as_deref() == Some("amdgpu"))
            .unwrap_or_else(|| device.join("hwmon"))
            .join("power1_cap");
    }
}

#[derive(Debug)]
pub struct ControlChanged(pub &'static str);

impl std::fmt::Display for ControlChanged {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.0)
    }
}
impl std::error::Error for ControlChanged {}

pub fn restore_cap(pending: &mut Option<PendingPowerCap>) -> anyhow::Result<()> {
    restore_cap_with(pending, |path, mv| fs::write(path, mv.to_string()), false)
}

// During rollback a cap problem must not strand an independently owned clock or voltage.
// Keep the receipt across commits and report any unresolved cap after the GPU readback.
struct CapProtection {
    restoring: bool,
    baseline_error: Option<anyhow::Error>,
    cap_error: Option<anyhow::Error>,
}

impl CapProtection {
    fn new(restoring: bool) -> Self {
        Self {
            restoring,
            baseline_error: None,
            cap_error: None,
        }
    }

    fn prepare(
        &mut self,
        device: &Path,
        pending: &mut Option<PendingPowerCap>,
        write_cap: impl FnOnce(&Path, u64) -> io::Result<()>,
    ) -> anyhow::Result<()> {
        use anyhow::Context;
        if self.restoring {
            if let Some(cap) = pending {
                match cap.adopt_external_value() {
                    Ok(true) => self.baseline_error = Some(ControlChanged(
                        "power cap changed externally; restoring the owned GPU settings and retaining the external cap",
                    ).into()),
                    Err(e) => self.baseline_error = Some(anyhow::Error::from(e).context("cannot read the cap before GPU rollback")),
                    Ok(false) => {}
                }
                return Ok(());
            }
        } else {
            restore_cap_with(pending, write_cap, false)?;
        }
        match power_cap(device).context("reading the current power cap") {
            Ok(cap) => *pending = pending_power_cap(cap),
            Err(error) if self.restoring => self.baseline_error = Some(error),
            Err(error) => return Err(error),
        }
        Ok(())
    }

    fn after_commit(
        &mut self,
        pending: &mut Option<PendingPowerCap>,
        write_cap: impl FnOnce(&Path, u64) -> io::Result<()>,
    ) -> anyhow::Result<()> {
        let result = restore_cap_with(pending, write_cap, true);
        if self.restoring {
            self.cap_error = result.err();
            Ok(())
        } else {
            result
        }
    }

    fn finish(self) -> anyhow::Result<()> {
        if let Some(error) = self.cap_error {
            return Err(
                error.context("Radeon GPU settings restored; could not verify the power cap")
            );
        }
        self.baseline_error.map_or(Ok(()), Err)
    }
}

fn restore_cap_with(
    pending: &mut Option<PendingPowerCap>,
    write_cap: impl FnOnce(&Path, u64) -> io::Result<()>,
    just_committed: bool,
) -> anyhow::Result<()> {
    use anyhow::{ensure, Context};
    let Some(cap) = pending.as_mut() else {
        return Ok(());
    };
    let current: u64 = read_trimmed(&cap.path)?.parse()?;
    if current != cap.original {
        if just_committed && cap.firmware_cap.is_none() {
            cap.firmware_cap = Some(current);
        }
        if cap.firmware_cap != Some(current) {
            return Err(ControlChanged(
                "power cap changed outside PenguinBurner; leaving its current value intact",
            )
            .into());
        }
        write_cap(&cap.path, cap.original)
            .with_context(|| format!("restoring original power cap of {} µW", cap.original))?;
        let actual: u64 = read_trimmed(&cap.path)?.parse()?;
        ensure!(
            actual == cap.original,
            "restoring original power cap of {} µW read back {actual} µW",
            cap.original
        );
    }
    *pending = None;
    Ok(())
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct ScanSettings {
    pub offset_mv: i32,
    // An offset and an absolute ceiling are distinct sysfs protocols.
    pub sclk_offset_mhz: Option<i32>,
    pub sclk_max_mhz: Option<i32>,
    pub mclk_max_mhz: Option<i32>,
}

impl ScanSettings {
    pub fn read_owned(self, od: &Overdrive) -> anyhow::Result<Self> {
        use anyhow::Context;
        let read = |requested: Option<i32>, actual: Option<i32>, name| {
            requested.map(|_| actual.context(name)).transpose()
        };
        Ok(Self {
            offset_mv: od
                .offset_mv
                .context("missing AMD voltage-offset readback")?,
            sclk_max_mhz: read(
                self.sclk_max_mhz,
                od.sclk_max_mhz,
                "missing AMD clock-ceiling readback",
            )?,
            sclk_offset_mhz: read(
                self.sclk_offset_mhz,
                od.sclk_offset_mhz,
                "missing signed AMD clock-offset readback",
            )?,
            mclk_max_mhz: read(
                self.mclk_max_mhz,
                od.mclk_max_mhz,
                "missing AMD memory-ceiling readback",
            )?,
        })
    }

    pub fn validate(&self, od: &Overdrive) -> anyhow::Result<()> {
        anyhow::ensure!(
            od.permits(self.offset_mv),
            "requested AMD offset {} mV outside the allowed range",
            self.offset_mv
        );
        if let Some(mhz) = self.sclk_offset_mhz {
            anyhow::ensure!(
                self.sclk_max_mhz.is_none() && self.mclk_max_mhz.is_none(),
                "Signed AMD core offset cannot be combined with absolute core or memory clocks"
            );
            anyhow::ensure!(od.sclk_offset_min_mhz.zip(od.sclk_offset_max_mhz).is_some_and(|(lo,hi)| (lo..=hi).contains(&mhz)),
                "requested AMD core offset {mhz} MHz is unsupported or outside the reported signed SCLK_OFFSET range");
        }
        if let Some(mhz) = self.mclk_max_mhz {
            anyhow::ensure!(od.mclk_limit_max_mhz.is_some_and(|max| mhz > 0 && mhz <= max), "requested VRAM ceiling {mhz} MHz is unsupported or outside the desktop Navi 23 limits");
        }
        if let Some(mhz) = self.sclk_max_mhz {
            anyhow::ensure!(od.sclk_min_mhz.zip(od.sclk_limit_max_mhz).is_some_and(|(lo,hi)|(lo..=hi).contains(&mhz)),
                "requested AMD clock ceiling {mhz} MHz is unsupported or outside the current desktop Navi 23 limits");
        }
        Ok(())
    }
}

pub fn change(
    device: &Path,
    settings: ScanSettings,
    pending: &mut Option<PendingPowerCap>,
    restoring: bool,
) -> anyhow::Result<()> {
    change_with(
        device,
        settings,
        pending,
        restoring,
        |command| fs::write(device.join(OD), command),
        |path, v| fs::write(path, v.to_string()),
    )
}

pub(crate) fn change_with(
    device: &Path,
    settings: ScanSettings,
    pending: &mut Option<PendingPowerCap>,
    restoring: bool,
    mut write_od: impl FnMut(&str) -> io::Result<()>,
    mut write_cap: impl FnMut(&Path, u64) -> io::Result<()>,
) -> anyhow::Result<()> {
    use anyhow::{ensure, Context};
    // Complete a previously interrupted cap restoration before sampling a new baseline.
    let mut protection = CapProtection::new(restoring);
    protection.prepare(device, pending, &mut write_cap)?;
    write_od(&format!("vo {}\n", settings.offset_mv)).context("staging the voltage offset")?;
    if let Some(mhz) = settings.sclk_offset_mhz {
        // smu_v14_0_2_od_edit_dpm_table takes one parameter for GfxclkFoffset.
        write_od(&format!("s {mhz}\n")).context("staging the signed SCLK offset")?;
    }
    if let Some(mhz) = settings.sclk_max_mhz {
        write_od(&format!("s 1 {mhz}\n")).context("staging the maximum SCLK")?;
    }
    if let Some(mhz) = settings.mclk_max_mhz {
        write_od(&format!("m 1 {mhz}\n")).context("staging the maximum MCLK")?;
    }
    let committed = write_od("c\n");
    protection.after_commit(pending, write_cap)?;
    committed.context("committing AMD scan settings")?;
    ensure!(
        settings.read_owned(&read_table(device)?)? == settings,
        "AMD scan settings readback did not match {settings:?}"
    );
    protection.finish()
}

fn pending_power_cap(cap: Option<(PathBuf, u64)>) -> Option<PendingPowerCap> {
    cap.map(|(path, original)| {
        let firmware_cap = read_trimmed(&path.with_file_name("power1_cap_default"))
            .ok()
            .and_then(|v| v.parse().ok());
        PendingPowerCap {
            path,
            original,
            firmware_cap,
        }
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    // RDNA4 table captured by the Tux Burner author on an RX 9070 XT.
    const RDNA4: &str = "OD_SCLK_OFFSET:\n300Mhz\nOD_MCLK:\n0: 676Mhz\n1: 1375MHz\nOD_RANGE:\nSCLK_OFFSET: -500Mhz 1000Mhz\nMCLK: 97Mhz 1500Mhz\nVDDGFX_OFFSET: -200mv 0mv\nOD_VDDGFX_OFFSET:\n-110mV\n";
    // Navi 23 (sienna_cichlid) exposes VddGfxOffset and only clock ranges.
    const RDNA2: &str = "OD_SCLK:\0\n0: 500Mhz\n1: 2491Mhz\nOD_MCLK:\n1: 1000Mhz\nOD_VDDGFX_OFFSET:\n0mV\nOD_RANGE:\nSCLK: 500Mhz 3000Mhz\nMCLK: 674Mhz 1200Mhz\n\0\0";

    #[test]
    fn reads_only_the_recognized_per_part_reference_layout() {
        let mut table = vec![0; 2470];
        table[..7].copy_from_slice(&[0xa6, 9, 18, 0, 2, 0x22, 3]);
        table[15] = 0x83;
        table[802] = 6;
        table[0x680] = 1;
        table[0x734] = 3;
        for (i, raw) in [3000u16, 3400, 3800, 4175, 4800].iter().enumerate() {
            table[0x382 + 2 * i..0x384 + 2 * i].copy_from_slice(&raw.to_le_bytes());
        }
        assert_eq!(
            navi23_reference_mv(&table),
            Some([750., 850., 950., 1043.75, 1200.])
        );
        assert!(navi23_reference_mv(&table[..100]).is_none());
        for offset in [0, 2, 3, 4, 5, 15, 802, 0x680, 0x734] {
            table[offset] ^= 1;
            assert!(navi23_reference_mv(&table).is_none());
            table[offset] ^= 1;
        }
        table[0x384..0x386].copy_from_slice(&3000u16.to_le_bytes());
        assert!(navi23_reference_mv(&table).is_none());
    }

    #[test]
    fn parse_reported_ranges_and_absolute_or_offset_clocks() {
        let rdna4 = Overdrive::parse(RDNA4, None);
        assert_eq!(rdna4.reason(), None);
        assert_eq!(rdna4.sclk_limit_max_mhz, None);
        assert_eq!(rdna4.offset_range_source, Some("driver"));
        assert_eq!(rdna4.sclk_offset_mhz, Some(300));
        assert_eq!(rdna4.sclk_max_mhz, None);
        assert_eq!(rdna4.offset_mv, Some(-110));
        assert!(rdna4.permits(-150));
        assert!(!rdna4.permits(-151));
        let rdna3 = Overdrive::parse(&format!("{RDNA2}\nVDDGFX_OFFSET: -100mV 10mV\n"), None);
        assert_eq!(rdna3.offset_range_source, Some("driver"));
        assert_eq!(rdna3.sclk_max_mhz, Some(2491));
        assert_eq!(rdna3.sclk_limit_max_mhz, None);
        assert_eq!(rdna3.sclk_offset_mhz, None);
        assert!(rdna3.permits(-100));
        assert!(!rdna3.permits(-101));
        assert!(!rdna3.permits(1));
    }

    #[test]
    fn signed_core_range_requires_one_matching_section_and_one_valid_driver_range() {
        let clock_range = "SCLK_OFFSET: -500Mhz 1000Mhz";
        let section = "OD_SCLK_OFFSET:\n300Mhz";
        let good = Overdrive::parse(RDNA4, None);
        assert_eq!(
            (good.sclk_offset_min_mhz, good.sclk_offset_max_mhz),
            (Some(-500), Some(1000))
        );
        for table in [
            RDNA4.replace(clock_range, ""),
            RDNA4.replace(clock_range, "SCLK_OFFSET: 400Mhz 1000Mhz"),
            RDNA4.replace(clock_range, "SCLK_OFFSET: 500Mhz -500Mhz"),
            RDNA4.replace(clock_range, "SCLK_OFFSET: -500Mhz 100000Mhz"),
            RDNA4.replace(clock_range, &format!("{clock_range}\n{clock_range}")),
            RDNA4.replace(clock_range, &format!("{clock_range}\nSCLK: 500Mhz 2500Mhz")),
            RDNA4.replace(section, &format!("{section}\n{section}")),
            RDNA4.replace(section, &format!("{section}\n301Mhz")),
            RDNA4.replace(section, &format!("{section}\nOD_SCLK:")),
            RDNA4.replace(section, "OD_SCLK_OFFSET:\ninvalid"),
        ] {
            let card = Overdrive::parse(&table, None);
            assert!(card.sclk_offset_min_mhz.is_none() && card.sclk_offset_max_mhz.is_none());
            assert!(card.permits(-10));
        }
        let mixed = Overdrive::parse(&format!("{RDNA2}\nOD_SCLK_OFFSET:\ninvalid"), Some(RX_6600));
        assert!(mixed.sclk_limit_max_mhz.is_none() && mixed.sclk_offset_max_mhz.is_none());
    }

    #[test]
    fn range_less_navi23_requires_positive_identity_and_recoverable_offset() {
        let card = Overdrive::parse(RDNA2, Some(RX_6600));
        assert_eq!(card.reason(), None);
        assert_eq!(card.offset_range_source, Some("navi23-experimental"));
        assert_eq!(card.sclk_limit_max_mhz, Some(3000));
        assert_eq!(card.mclk_max_mhz, Some(1000));
        assert_eq!(card.mclk_limit_max_mhz, Some(1200));
        assert!(card.permits(-30) && !card.permits(-31));
        let outside = Overdrive::parse(&RDNA2.replace("0mV", "-40mV"), Some(RX_6600));
        assert!(outside.reason().unwrap().contains("recoverable"));
        let xt = Overdrive::parse(RDNA2, Some(RX_6600_XT));
        assert!(xt.permits(-110) && !xt.permits(-111));
        let bounded = Overdrive::parse(
            &format!("{RDNA2}\nVDDGFX_OFFSET: -50mV 0mV"),
            Some(RX_6600_XT),
        );
        assert!(bounded.permits(-50) && !bounded.permits(-51));
        let unknown = Overdrive::parse(RDNA2, None);
        assert!(unknown.min_offset_mv.is_none());
        for broken in [
            RDNA2.replace("OD_VDDGFX_OFFSET:", "OTHER:"),
            RDNA2.replace("OD_SCLK:", "OD_CCLK:"),
            RDNA2.replace("OD_RANGE:", "OD_OTHER:"),
            format!("{RDNA2}\nVDDGFX_OFFSET: 10mV -10mV"),
            format!("{RDNA2}\nVDDGFX_OFFSET:"),
            format!("{RDNA2}\nVDDGFX_OFFSET: -30W 0mV"),
        ] {
            let card = Overdrive::parse(&broken, Some(RX_6600));
            assert!(!card.permits(-10) && card.reason().is_some(), "{broken}");
        }
    }

    #[test]
    fn restrict_range_less_experiment_to_identified_desktop_boards() {
        let root = tempfile::tempdir().unwrap();
        fs::write(root.path().join(OD), RDNA2).unwrap();
        fs::write(root.path().join("device"), "0x73ff").unwrap();
        assert!(!read_table(root.path()).unwrap().permits(-10));
        for (revision, allowed) in [
            ("0xc1", true),
            ("0xc7", true),
            ("0xc3", false),
            ("0xcb", false),
            ("0xff", false),
        ] {
            fs::write(root.path().join("revision"), revision).unwrap();
            let card = read_table(root.path()).unwrap();
            assert_eq!(card.permits(-10), allowed);
            assert_eq!(card.sclk_limit_max_mhz, allowed.then_some(3000));
        }
        fs::write(root.path().join("revision"), "0xc1").unwrap();
        fs::write(root.path().join("device"), "0x73df").unwrap();
        assert!(!read_table(root.path()).unwrap().permits(-10));
    }

    #[test]
    fn board_identity_includes_subsystem_revision_and_valid_device_unique_id() {
        let root = tempfile::tempdir().unwrap();
        let d = root.path();
        fs::write(d.join("subsystem_vendor"), "0x1da2\n").unwrap();
        fs::write(d.join("subsystem_device"), "0x448e\n").unwrap();
        let base = "1002/0x73ff/0x1da2/0x448e/0xc1";
        for invalid in ["0000000000000000", "ffffffffffffffff", "unknown"] {
            fs::write(d.join("unique_id"), invalid).unwrap();
            assert_eq!(board_id(d, "0x73ff", Some("0xc1")), base);
        }
        fs::write(d.join("unique_id"), "0xabcdef1234567890\n").unwrap();
        assert_eq!(
            board_id(d, "0x73ff", Some("0xc1")),
            format!("{base}/abcdef1234567890")
        );
    }

    #[test]
    fn discovery_keeps_a_read_only_card_and_isolates_other_devices() {
        let root = tempfile::tempdir().unwrap();
        for (bdf, vendor) in [
            ("0000:ab:1f.7", "0x1002"),
            ("0001:ab:1f.7", "0x10de"),
            ("unbind", "0x1002"),
        ] {
            let d = root.path().join(bdf);
            fs::create_dir(&d).unwrap();
            fs::write(d.join("vendor"), vendor).unwrap();
            fs::write(d.join("device"), "0x73ff").unwrap();
        }
        let path = root.path().join("0000:ab:1f.7/vbios_version");
        for value in [None, Some("  \n")] {
            if let Some(value) = value {
                fs::write(&path, value).unwrap();
            }
            let reported = serde_json::to_value(cards(root.path(), false).unwrap()).unwrap();
            assert!(reported[0].get("vbios_version").is_none());
        }
        fs::write(path, "113-TEST-REV0\n").unwrap();
        let cards = cards(root.path(), false).unwrap();
        assert_eq!(cards.len(), 1);
        assert_eq!(cards[0].pci_bus_id, "0000:ab:1f.7");
        assert!(!cards[0].can_set_offset);
        assert_eq!(cards[0].vbios_version.as_deref(), Some("113-TEST-REV0"));
        for bdf in [
            "../device",
            "ab:00.0",
            "0000:ab:20.0",
            "0000:ab:00.8",
            "0000:ab:0g.0",
        ] {
            assert!(!valid_bdf(bdf));
        }
    }

    #[test]
    fn commits_verify_the_actual_offset_and_preserve_the_preexisting_cap() {
        let root = tempfile::tempdir().unwrap();
        let dir = root.path();
        fs::write(dir.join("device"), "0x7550").unwrap();
        fs::write(dir.join(OD), RDNA4).unwrap();
        let hwmon = dir.join("hwmon/hwmon4");
        fs::create_dir_all(&hwmon).unwrap();
        fs::write(hwmon.join("name"), "amdgpu").unwrap();
        let cap = hwmon.join("power1_cap");
        fs::write(&cap, "190000000").unwrap();
        let mut commands = Vec::new();
        let mut pending = None;
        change_with(
            dir,
            ScanSettings {
                sclk_offset_mhz: None,
                offset_mv: -10,
                mclk_max_mhz: None,
                sclk_max_mhz: None,
            },
            &mut pending,
            false,
            |command| {
                commands.push(command.to_owned());
                if command == "c\n" {
                    fs::write(&cap, "300000000")?;
                    fs::write(dir.join(OD), RDNA4.replace("-110mV", "-10mV"))?;
                }
                Ok(())
            },
            |path, v| fs::write(path, v.to_string()),
        )
        .unwrap();
        assert_eq!(commands, ["vo -10\n", "c\n"]);
        assert_eq!(fs::read_to_string(&cap).unwrap(), "190000000");
        assert!(change_with(
            dir,
            ScanSettings {
                sclk_offset_mhz: None,
                offset_mv: -20,
                mclk_max_mhz: None,
                sclk_max_mhz: None
            },
            &mut pending,
            false,
            |_| Ok(()),
            |path, v| fs::write(path, v.to_string())
        )
        .unwrap_err()
        .to_string()
        .contains("readback"));
    }
}
