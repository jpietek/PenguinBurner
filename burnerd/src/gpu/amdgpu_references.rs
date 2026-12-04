//! Temporary Navi 23 per-part DFLL reference trials. The driver accepts one
//! complete PowerPlay table per write and may cache it even if the SMU reset fails.
use super::{read_table, read_trimmed, ControlChanged, ScanSettings, OD};
use anyhow::{bail, ensure, Context, Result};
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};

const REF_START: usize = 0x382;
/// Deepest trial per reference, in 6.25 mV steps (25 quarter-mV table units).
pub const MAX_STEPS: u8 = 4;
pub type References = [u16; 5];

pub fn decode(table: &[u8]) -> Option<References> {
    // ATOM 18.0, outer revision 2, SMU payload at 802, format 0x83, revision 6.
    if table.len() != 2470
        || table[..7] != [0xa6, 9, 18, 0, 2, 0x22, 3]
        || table[15..17] != [0x83, 0]
        || table[802..806] != 6u32.to_le_bytes()
        || table[0x680] != 1 // GfxclkSource must select DFLL, rather than PLL.
        || table[0x734] != 3
    // DfllDroopModelSelect must select the per-part model.
    {
        return None;
    }
    let refs = std::array::from_fn(|i| {
        let start = REF_START + 2 * i;
        u16::from_le_bytes([table[start], table[start + 1]])
    });
    (refs[0] > 0 && refs.windows(2).all(|p| p[0] < p[1])).then_some(refs)
}

/// A recorded trial reference is the original lowered by whole steps within the cap.
fn trial_depth(start: u16, value: u16) -> bool {
    start
        .checked_sub(value)
        .is_some_and(|d| d % 25 == 0 && d / 25 <= u16::from(MAX_STEPS))
}

fn hwmon(device: &Path) -> Result<PathBuf> {
    for entry in fs::read_dir(device.join("hwmon"))? {
        let path = entry?.path();
        if read_trimmed(&path.join("name")).as_deref().ok() == Some("amdgpu") {
            return Ok(path);
        }
    }
    bail!("Missing amdgpu hardware monitor")
}

#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct Controls {
    pub clocks: ScanSettings,
    min_core: i32,
    mode: String,
    profile: u32,
    // The active profile's name, to refuse a CUSTOM profile that a reset cannot restore.
    #[serde(default)]
    profile_name: String,
    fan: u32,
    cap: Option<u64>,
    default_cap: u64,
    features: u64,
}

impl Controls {
    pub fn capture(device: &Path) -> Result<Self> {
        let hw = hwmon(device)?;
        let od = read_table(device)
            .context("Cannot verify current core, memory and voltage OverDrive settings")?;
        let clocks = ScanSettings {
            offset_mv: od.offset_mv.context("Missing GFX voltage offset")?,
            sclk_max_mhz: Some(od.sclk_max_mhz.context("Missing maximum core clock")?),
            mclk_max_mhz: Some(od.mclk_max_mhz.context("Missing maximum memory clock")?),
            sclk_offset_mhz: None,
        };
        clocks.validate(&od)?;
        let profiles = read_trimmed(&device.join("pp_power_profile_mode"))?;
        let active = profiles
            .lines()
            .find(|line| line.contains('*'))
            .context("Missing active power profile")?;
        let mask = read_trimmed(&device.join("pp_features"))?;
        let words: Vec<_> = mask
            .lines()
            .next()
            .unwrap_or("")
            .split_whitespace()
            .collect();
        ensure!(
            words.len() == 5 && words[0] == "features" && words[1] == "high:" && words[3] == "low:",
            "Unknown SMU feature mask"
        );
        let value = |word: &str| u32::from_str_radix(word.trim_start_matches("0x"), 16);
        Ok(Self {
            clocks,
            min_core: od.sclk_min_mhz.context("Missing minimum core clock")?,
            mode: read_trimmed(&device.join("power_dpm_force_performance_level"))?,
            profile: active
                .split_whitespace()
                .next()
                .context("Missing power profile index")?
                .parse()?,
            profile_name: active
                .split_whitespace()
                .nth(1)
                .unwrap_or("")
                .trim_end_matches(':')
                .trim_end_matches('*')
                .to_owned(),
            fan: read_trimmed(&hw.join("pwm1_enable"))?.parse()?,
            cap: read_trimmed(&hw.join("power1_cap"))
                .ok()
                .and_then(|v| v.parse().ok()),
            default_cap: read_trimmed(&hw.join("power1_cap_default"))?.parse()?,
            features: (u64::from(value(words[2])?) << 32) | u64::from(value(words[4])?),
        })
    }

    pub fn check_start(device: &Path) -> Result<Self> {
        fs::OpenOptions::new()
            .write(true)
            .open(device.join("pp_table"))
            .context("PowerPlay table is not writable by the daemon")?;
        let controls =
            Self::capture(device).context("Cannot verify current GPU tuning controls")?;
        controls.eligible()?;
        Ok(controls)
    }

    fn eligible(&self) -> Result<()> {
        ensure!(
            self.features & (1 << 1) != 0,
            "Firmware reference trials require active Navi 23 GFX clock DPM"
        );
        // Each requirement names the control a tester has to reset.
        ensure!(
            self.mode == "auto",
            "Five-point calibration needs the automatic performance level (currently {})",
            self.mode
        );
        // Any built-in profile is restored by index after a table reset; newer
        // kernels can default a discrete card to 3D_FULL_SCREEN rather than BOOTUP_DEFAULT.
        ensure!(
            !self.profile_name.contains("CUSTOM"),
            "Five-point calibration needs a built-in power profile; a CUSTOM profile cannot be restored after the table reset"
        );
        ensure!(
            self.fan == 2,
            "Five-point calibration needs automatic fan control; close fan-curve tools such as CoreCtrl or LACT"
        );
        ensure!(
            self.default_cap > 0 && self.cap == Some(self.default_cap),
            "Five-point calibration needs the default power cap"
        );
        ensure!(
            self.clocks.offset_mv == 0,
            "Five-point calibration starts from a 0 mV voltage offset (currently {} mV)",
            self.clocks.offset_mv
        );
        Ok(())
    }

    // Only re-stage inputs if the immediately preceding SMU table reset changed them.
    fn reinstate(&self, device: &Path, observed: &Self) -> Result<()> {
        if self == observed {
            return Ok(());
        }
        if self.features != observed.features {
            fs::write(device.join("pp_features"), format!("0x{:x}", self.features))?;
        }
        if self.profile != observed.profile {
            fs::write(
                device.join("pp_power_profile_mode"),
                self.profile.to_string(),
            )?;
        }
        if self.clocks != observed.clocks || self.min_core != observed.min_core {
            let path = device.join(OD);
            if self.min_core != observed.min_core {
                fs::write(&path, format!("s 0 {}\n", self.min_core))?;
            }
            if self.clocks.sclk_max_mhz != observed.clocks.sclk_max_mhz {
                fs::write(
                    &path,
                    format!(
                        "s 1 {}\n",
                        self.clocks
                            .sclk_max_mhz
                            .context("missing captured core clock")?
                    ),
                )?;
            }
            if self.clocks.mclk_max_mhz != observed.clocks.mclk_max_mhz {
                fs::write(
                    &path,
                    format!(
                        "m 1 {}\n",
                        self.clocks
                            .mclk_max_mhz
                            .context("missing captured memory clock")?
                    ),
                )?;
            }
            if self.clocks.offset_mv != observed.clocks.offset_mv {
                fs::write(&path, format!("vo {}\n", self.clocks.offset_mv))?;
            }
            fs::write(&path, "c\n")?;
        }
        let hw = hwmon(device)?;
        if let Some(cap) = self.cap {
            if read_trimmed(&hw.join("power1_cap"))?.parse::<u64>()? != cap {
                fs::write(hw.join("power1_cap"), cap.to_string())?;
            }
        }
        if self.fan != observed.fan {
            fs::write(hw.join("pwm1_enable"), self.fan.to_string())?;
        }
        if self.mode != observed.mode {
            fs::write(device.join("power_dpm_force_performance_level"), &self.mode)?;
        }
        let mut after = Self::capture(device)?;
        if self.cap.is_none() {
            // Cleanup can still confirm all other controls if the cap was already unreadable.
            after.cap = None;
        }
        ensure!(
            after == *self,
            "Could not restore pre-trial GPU controls after PowerPlay reset"
        );
        Ok(())
    }
}

type CoreWriter = fn(&Path, i32) -> Result<()>;
fn core_writer() -> CoreWriter {
    |device, mhz| {
        let path = device.join(OD);
        fs::write(&path, format!("s 1 {mhz}\n"))?;
        fs::write(path, "c\n")?;
        Ok(())
    }
}

type OffsetWriter = fn(&Path, i32) -> Result<()>;
fn offset_writer() -> OffsetWriter {
    |device, mv| {
        let path = device.join(OD);
        fs::write(&path, format!("vo {mv}\n"))?;
        fs::write(path, "c\n")?;
        Ok(())
    }
}

#[derive(serde::Serialize, serde::Deserialize)]
pub struct Trial {
    #[serde(skip)]
    pub(crate) record: Option<std::sync::Arc<crate::amd_recovery::Record>>,
    original: Vec<u8>,
    owned: Vec<u8>,
    // For an ambiguous sysfs failure either previous or attempted bytes can be visible.
    previous: Option<Vec<u8>>,
    controls: Controls,
    observed_after_reset: Option<Controls>,
    owned_core: Option<i32>,
    // A sysfs write that reports failure can leave an invisible staged clock.
    previous_core: Option<i32>,
    // Global voltage offset held under the trial, such as a verified global
    // undervolt. Each table upload drops it to the captured value first.
    #[serde(default)]
    owned_offset: i32,
    #[serde(default)]
    previous_offset: Option<i32>,
    #[serde(skip, default = "core_writer")]
    write_core: CoreWriter,
    #[serde(skip, default = "offset_writer")]
    write_offset: OffsetWriter,
}

impl Trial {
    fn checkpoint(&self) -> Result<()> {
        if let Some(record) = &self.record {
            record.write("references", self)?;
        }
        Ok(())
    }

    pub fn acquire(device: &Path, expected: References, core: Option<i32>) -> Result<Self> {
        ensure!(
            read_trimmed(&device.join("vendor"))? == "0x1002"
                && read_trimmed(&device.join("device"))? == "0x73ff"
                && read_trimmed(&device.join("revision"))? == "0xc1",
            "Firmware reference trials require a desktop RX 6600 XT (73ff:c1)"
        );
        let path = device.join("pp_table");
        let original = fs::read(&path)?;
        ensure!(
            decode(&original) == Some(expected),
            "Unrecognized or changed Navi 23 five-reference table"
        );
        // Verify a kernel-writable interface without issuing a write.
        let controls = Controls::check_start(device)?;
        if let Some(clock) = core {
            ensure!(
                controls.clocks.sclk_max_mhz == Some(clock),
                "Core clock changed before acquiring the reference lease"
            );
            ensure!(
                read_table(device)?
                    .sclk_limit_max_mhz
                    .is_some_and(|max| clock < max),
                "No available core clock headroom for reference trials"
            );
        }
        Ok(Self {
            owned_core: core,
            previous_core: None,
            owned_offset: controls.clocks.offset_mv,
            previous_offset: None,
            record: None,
            write_core: core_writer(),
            write_offset: offset_writer(),
            owned: original.clone(),
            original,
            previous: None,
            controls,
            observed_after_reset: None,
        })
    }

    pub fn clocks(&self) -> ScanSettings {
        self.controls.clocks
    }
    pub fn pending_recovery(&self) -> bool {
        self.previous.is_some() || self.previous_core.is_some() || self.previous_offset.is_some()
    }
    pub fn core(&self) -> Option<i32> {
        self.owned_core
    }
    pub fn offset(&self) -> i32 {
        self.owned_offset
    }
    pub(crate) fn validate_recovery_image(&self) -> Result<()> {
        let baseline =
            decode(&self.original).context("Invalid original PowerPlay recovery table")?;
        for image in std::iter::once(&self.owned).chain(self.previous.iter()) {
            let refs = decode(image).context("Invalid trial PowerPlay recovery table")?;
            ensure!(
                image[..REF_START] == self.original[..REF_START]
                    && image[REF_START + 10..] == self.original[REF_START + 10..]
                    && baseline
                        .iter()
                        .zip(refs)
                        .all(|(start, v)| trial_depth(*start, v)),
                "Recorded PowerPlay table contains changes outside the trial references"
            );
        }
        Ok(())
    }

    pub fn original_references(&self) -> References {
        decode(&self.original).expect("validated table")
    }
    fn precheck(&self, device: &Path) -> Result<(Vec<u8>, Controls)> {
        let live = fs::read(device.join("pp_table"))?;
        if live != self.owned && self.previous.as_ref() != Some(&live) {
            return Err(ControlChanged(
                "PowerPlay table changed externally; leaving this table intact",
            )
            .into());
        }
        let controls = Controls::capture(device)?;
        let mut allowed = self.controls.clone();
        if allowed.cap.is_none() {
            // Only rollback can adopt an unreadable cap. Never claim its value on readback.
            allowed.cap = controls.cap;
        }
        if let Some(mhz) = self.owned_core {
            allowed.clocks.sclk_max_mhz = Some(mhz);
        }
        allowed.clocks.offset_mv = self.owned_offset;
        let mut previous = allowed.clone();
        previous.clocks.sclk_max_mhz = self.previous_core;
        let mut previous_offset = allowed.clone();
        if let Some(mv) = self.previous_offset {
            previous_offset.clocks.offset_mv = mv;
        }
        if controls != allowed
            && controls != previous
            && controls != previous_offset
            && self.observed_after_reset.as_ref() != Some(&controls)
        {
            return Err(ControlChanged(
                "GPU controls changed externally; leaving this configuration intact",
            )
            .into());
        }
        Ok((live, controls))
    }

    fn upload(
        &mut self,
        device: &Path,
        live: Vec<u8>,
        desired: Vec<u8>,
        writer: impl FnOnce(&Path, &[u8]) -> Result<()>,
    ) -> Result<()> {
        if self.precheck(device)?.0 != live {
            return Err(
                ControlChanged("PowerPlay table changed before upload; leaving it intact").into(),
            );
        }
        self.previous = Some(live);
        self.owned = desired;
        let path = device.join("pp_table");
        self.checkpoint()?;
        let sent = writer(&path, &self.owned);
        self.observed_after_reset = Controls::capture(device).ok();
        self.checkpoint()?;
        sent.context("PowerPlay firmware upload failed")?;
        ensure!(
            fs::read(path)? == self.owned,
            "PowerPlay readback differs after upload"
        );
        let observed = self
            .observed_after_reset
            .as_ref()
            .context("Cannot verify GPU controls after firmware reset")?;
        if let Err(error) = self.controls.reinstate(device, observed) {
            // Restaging several controls can fail partway. Preserve the observed
            // result of our own writes for the next conditional cleanup.
            if let Ok(partial) = Controls::capture(device) {
                self.observed_after_reset = Some(partial);
                self.checkpoint()?;
            }
            return Err(error);
        }
        ensure!(
            fs::read(device.join("pp_table"))? == self.owned,
            "PowerPlay readback changed during verification"
        );
        self.previous = None;
        self.observed_after_reset = None;
        self.checkpoint()
    }

    fn set_core(&mut self, device: &Path, target: i32) -> Result<()> {
        let (_, before) = self.precheck(device)?;
        let current = before.clocks.sclk_max_mhz.context("Missing core clock")?;
        if self.previous_core.is_none() && self.owned_core == Some(target) {
            return Ok(());
        }
        self.previous_core = Some(current);
        self.owned_core = Some(target);
        self.checkpoint()?;
        (self.write_core)(device, target)?;
        let (_, after) = self.precheck(device)?;
        ensure!(
            after.clocks.sclk_max_mhz == Some(target),
            "Reference trial core clock readback differs after commit"
        );
        self.previous_core = None;
        self.checkpoint()
    }

    fn set_offset(&mut self, device: &Path, target: i32) -> Result<()> {
        let (_, before) = self.precheck(device)?;
        if self.previous_offset.is_none() && self.owned_offset == target {
            return Ok(());
        }
        ensure!(
            read_table(device)?.permits(target),
            "Reference trial voltage offset {target} mV is outside the allowed range"
        );
        self.previous_offset = Some(before.clocks.offset_mv);
        self.owned_offset = target;
        self.checkpoint()?;
        (self.write_offset)(device, target)?;
        let (_, after) = self.precheck(device)?;
        ensure!(
            after.clocks.offset_mv == target,
            "Reference trial voltage offset readback differs after commit"
        );
        self.previous_offset = None;
        self.checkpoint()
    }

    /// Hold a global undervolt under the calibration trials; release restores the captured one.
    pub fn hold_offset(&mut self, device: &Path, expected: i32, target: i32) -> Result<()> {
        ensure!(
            !self.pending_recovery(),
            "Release and restore the pending PowerPlay trial before another change"
        );
        ensure!(
            expected == self.owned_offset,
            "Missing or stale expected reference trial voltage offset"
        );
        ensure!(
            target <= 0,
            "Reference trials only hold an undervolt offset"
        );
        self.set_offset(device, target)
    }

    pub fn set(
        &mut self,
        device: &Path,
        expected: References,
        steps: [u8; 5],
        core: Option<(i32, i32)>,
    ) -> Result<References> {
        ensure!(
            !self.pending_recovery(),
            "Release and restore the pending PowerPlay trial before another change"
        );
        let (live, _) = self.precheck(device)?;
        ensure!(
            decode(&live) == Some(expected),
            "Firmware references changed since last read"
        );
        let original_core = self
            .controls
            .clocks
            .sclk_max_mhz
            .context("Missing original core ceiling")?;
        ensure!(
            core.map(|(expected, _)| expected) == self.owned_core,
            "Missing or stale expected reference trial core clock"
        );
        if let Some((_, target)) = core {
            ensure!(
                read_table(device)?
                    .sclk_limit_max_mhz
                    .is_some_and(|max| (original_core..=max).contains(&target)),
                "Reference trial core clock outside the captured baseline and driver limit"
            );
        }
        let mut next = self.original.clone();
        let original_refs = self.original_references();
        for (i, step) in steps.into_iter().enumerate() {
            ensure!(
                step <= MAX_STEPS,
                "Each reference allows 0 to {MAX_STEPS} steps of 6.25 mV"
            );
            let q2 = original_refs[i]
                .checked_sub(25 * u16::from(step))
                .context("Reference underflow")?;
            next[REF_START + 2 * i..REF_START + 2 * i + 2].copy_from_slice(&q2.to_le_bytes());
        }
        let references = decode(&next)
            .context("Steps must preserve positive strictly increasing reference voltages")?;
        if live != next {
            let held = self.owned_offset;
            if self.owned_core.is_some() {
                self.set_core(device, original_core)?;
            }
            // The upload's SMU reset re-applies the captured controls; restage our
            // offset only after the new table has been verified.
            self.set_offset(device, self.controls.clocks.offset_mv)?;
            self.upload(device, live, next, write_table)?;
            self.set_offset(device, held)?;
        }
        if let Some((_, target)) = core {
            self.set_core(device, target)?;
        }
        Ok(references)
    }

    pub fn restore(&mut self, device: &Path, lact: bool) -> Result<()> {
        let mut cap_notice = None;
        let live = match self.precheck(device) {
            Ok((live, _)) => live,
            Err(error) if error.is::<ControlChanged>() && !lact => {
                let live = fs::read(device.join("pp_table"))?;
                if live != self.owned && self.previous.as_ref() != Some(&live) {
                    return Err(error);
                }
                let observed = Controls::capture(device)?;
                // Manual fan duty and manual DPM level masks are not captured, so the
                // SMU reset of a table upload could not re-apply them. Leave that owner alone.
                if observed.fan == 1 || observed.mode == "manual" {
                    return Err(error);
                }
                // The table is still ours, so restore it even when another program
                // changed unrelated controls. Adopt that program's current values so the
                // reinstatement after the upload re-applies them instead of ours.
                let mut adopted = observed.clone();
                let observed_core = observed.clocks.sclk_max_mhz;
                if self.owned_core.is_some() {
                    let ours = observed_core.is_some()
                        && (observed_core == self.owned_core
                            || observed_core == self.previous_core);
                    if ours {
                        // restore_core below lowers our raised ceiling to the original.
                        adopted.clocks.sclk_max_mhz = self.controls.clocks.sclk_max_mhz;
                    }
                    self.owned_core = observed_core;
                }
                let observed_offset = observed.clocks.offset_mv;
                if observed_offset == self.owned_offset
                    || Some(observed_offset) == self.previous_offset
                {
                    adopted.clocks.offset_mv = self.controls.clocks.offset_mv;
                }
                self.owned_offset = observed_offset;
                let mut others = adopted.clone();
                others.cap = self.controls.cap;
                if others != self.controls {
                    cap_notice = Some(
                        "GPU controls changed externally; original PowerPlay table restored and the new controls preserved",
                    );
                } else if self.controls.cap != observed.cap {
                    cap_notice = Some(if observed.cap.is_some() {
                        "Power cap changed externally; owned Radeon settings restored and external cap preserved"
                    } else {
                        "Owned Radeon settings restored; power cap was unreadable before rollback and cannot be verified"
                    });
                }
                self.controls = adopted;
                live
            }
            Err(error) => return Err(error),
        };
        let restore_core = self.owned_core.is_some()
            && (self.owned_core != self.controls.clocks.sclk_max_mhz
                || self.previous_core.is_some());
        let restore_offset =
            self.owned_offset != self.controls.clocks.offset_mv || self.previous_offset.is_some();
        if !self.pending_recovery() && live == self.original && !restore_core && !restore_offset {
            return cap_notice.map_or(Ok(()), |msg| Err(ControlChanged(msg).into()));
        }
        if lact {
            return Err(
                ControlChanged("LACT took control; leaving its PowerPlay table intact").into(),
            );
        }
        // Retrying the write even on identical cached bytes is necessary after an SMU error.
        if restore_core {
            self.set_core(
                device,
                self.controls
                    .clocks
                    .sclk_max_mhz
                    .context("Missing original core ceiling")?,
            )?;
        }
        if restore_offset {
            self.set_offset(device, self.controls.clocks.offset_mv)?;
        }
        if self.previous.is_some() || live != self.original {
            self.upload(device, live, self.original.clone(), write_table)?;
        }
        cap_notice.map_or(Ok(()), |msg| Err(ControlChanged(msg).into()))
    }
}

fn write_table(path: &Path, bytes: &[u8]) -> Result<()> {
    let count = fs::OpenOptions::new()
        .write(true)
        .open(path)?
        .write(bytes)?;
    ensure!(
        count == bytes.len(),
        "Short sysfs PowerPlay upload ({count} of {} bytes)",
        bytes.len()
    );
    Ok(())
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    pub const Q2: References = [3000, 3400, 3800, 4200, 4800];

    pub fn fixture(device: &Path) -> Vec<u8> {
        let hw = device.join("hwmon/hwmon0");
        fs::create_dir_all(&hw).unwrap();
        for (attr, value) in [
            ("name", "amdgpu"),
            ("pwm1_enable", "2"),
            ("power1_cap", "100000000"),
            ("power1_cap_default", "100000000"),
        ] {
            fs::write(hw.join(attr), value).unwrap();
        }
        for (attr,value) in [
            ("vendor","0x1002"),("device","0x73ff"),("revision","0xc1"),
            ("power_dpm_force_performance_level","auto"),
            ("pp_power_profile_mode","PROFILE_INDEX(NAME)\n 0 BOOTUP_DEFAULT*:"),
            ("pp_features","features high: 0x00003343 low: 0xa36b6dfb\n"),
            (OD,"OD_SCLK:\n0: 500Mhz\n1: 2491Mhz\nOD_MCLK:\n1: 1000MHz\nOD_VDDGFX_OFFSET:\n0mV\nOD_RANGE:\nSCLK: 500Mhz 3000Mhz\nMCLK: 674Mhz 1200Mhz\n"),
        ] {fs::write(device.join(attr),value).unwrap();}
        let mut table = vec![0; 2470];
        table[..7].copy_from_slice(&[0xa6, 9, 18, 0, 2, 0x22, 3]);
        table[15] = 0x83;
        table[802] = 6;
        table[0x680] = 1;
        table[0x734] = 3;
        for (i, q2) in Q2.iter().enumerate() {
            table[REF_START + 2 * i..REF_START + 2 * i + 2].copy_from_slice(&q2.to_le_bytes());
        }
        fs::write(device.join("pp_table"), &table).unwrap();
        table
    }

    pub fn simulate_clock(device: &Path, mhz: i32) -> Result<()> {
        let path = device.join(OD);
        let before = read_table(device)?
            .sclk_max_mhz
            .context("Missing simulated clock")?;
        let text = fs::read_to_string(&path)?;
        fs::write(
            path,
            text.replacen(&format!("1: {before}Mhz"), &format!("1: {mhz}Mhz"), 1),
        )?;
        Ok(())
    }

    pub fn use_simulated_clock(trial: &mut Trial) {
        trial.write_core = simulate_clock;
    }

    pub fn simulate_offset(device: &Path, mv: i32) -> Result<()> {
        let path = device.join(OD);
        let before = read_table(device)?
            .offset_mv
            .context("Missing simulated offset")?;
        let text = fs::read_to_string(&path)?;
        fs::write(
            path,
            text.replacen(
                &format!("OD_VDDGFX_OFFSET:\n{before}mV"),
                &format!("OD_VDDGFX_OFFSET:\n{mv}mV"),
                1,
            ),
        )?;
        Ok(())
    }

    pub fn use_simulated_offset(trial: &mut Trial) {
        trial.write_offset = simulate_offset;
    }

    #[test]
    fn held_global_offset_is_restaged_around_uploads_and_restored() {
        let tmp = tempfile::tempdir().unwrap();
        let d = tmp.path();
        let original = fixture(d);
        let mut trial = Trial::acquire(d, Q2, None).unwrap();
        trial.write_offset = |device, mv| {
            let log = device.join("offset_log");
            let before = fs::read_to_string(&log).unwrap_or_default();
            fs::write(log, format!("{before}{mv}\n"))?;
            simulate_offset(device, mv)
        };
        assert!(trial.hold_offset(d, -5, -90).is_err());
        assert!(trial.hold_offset(d, 0, -111).is_err());
        trial.hold_offset(d, 0, -90).unwrap();
        assert_eq!(read_table(d).unwrap().offset_mv, Some(-90));
        let refs = trial.set(d, Q2, [0, 1, 0, 0, 0], None).unwrap();
        assert_eq!(decode(&fs::read(d.join("pp_table")).unwrap()), Some(refs));
        assert_eq!(read_table(d).unwrap().offset_mv, Some(-90));
        // The offset drops to its captured value for the upload and returns after it.
        assert_eq!(
            fs::read_to_string(d.join("offset_log")).unwrap(),
            "-90\n0\n-90\n"
        );
        trial.restore(d, false).unwrap();
        assert_eq!(fs::read(d.join("pp_table")).unwrap(), original);
        assert_eq!(read_table(d).unwrap().offset_mv, Some(0));
        assert!(!trial.pending_recovery());
    }

    #[test]
    fn external_offset_change_restores_the_table_and_keeps_the_new_offset() {
        let tmp = tempfile::tempdir().unwrap();
        let d = tmp.path();
        let original = fixture(d);
        let mut trial = Trial::acquire(d, Q2, None).unwrap();
        use_simulated_offset(&mut trial);
        trial.hold_offset(d, 0, -20).unwrap();
        trial.set(d, Q2, [0, 1, 0, 0, 0], None).unwrap();
        simulate_offset(d, -10).unwrap();
        assert!(trial.restore(d, false).unwrap_err().is::<ControlChanged>());
        assert_eq!(fs::read(d.join("pp_table")).unwrap(), original);
        assert_eq!(read_table(d).unwrap().offset_mv, Some(-10));
        trial.restore(d, false).unwrap();
    }

    #[test]
    fn ambiguous_staged_clock_retries_even_when_original_still_reads_back() {
        let tmp = tempfile::tempdir().unwrap();
        let d = tmp.path();
        let original = fixture(d);
        let mut trial = Trial::acquire(d, Q2, Some(2491)).unwrap();
        trial.write_core = |device, target| {
            fs::write(device.join("staged_core"), target.to_string())?;
            bail!("injected OD commit failure")
        };
        let next = trial.set(d, Q2, [1; 5], Some((2491, 2491))).unwrap();
        assert!(trial.set(d, next, [1; 5], Some((2491, 2591))).is_err());
        assert_eq!(trial.previous_core, Some(2491));
        assert_eq!(read_table(d).unwrap().sclk_max_mhz, Some(2491));
        trial.write_core = |device, target| {
            fs::write(device.join("staged_core"), target.to_string())?;
            simulate_clock(device, target)
        };
        trial.restore(d, false).unwrap();
        assert_eq!(fs::read_to_string(d.join("staged_core")).unwrap(), "2491");
        assert_eq!(fs::read(d.join("pp_table")).unwrap(), original);
        assert!(!trial.pending_recovery());
    }

    #[test]
    fn eligibility_accepts_built_in_profiles_and_names_the_blocking_control() {
        let tmp = tempfile::tempdir().unwrap();
        let d = tmp.path();
        fixture(d);
        let profiles = d.join("pp_power_profile_mode");
        fs::write(
            &profiles,
            "PROFILE_INDEX(NAME)\n 0 BOOTUP_DEFAULT :\n 1 3D_FULL_SCREEN*:",
        )
        .unwrap();
        Trial::acquire(d, Q2, None).unwrap();
        fs::write(
            &profiles,
            "PROFILE_INDEX(NAME)\n 0 BOOTUP_DEFAULT :\n 6 CUSTOM*:",
        )
        .unwrap();
        let error = Trial::acquire(d, Q2, None).err().unwrap().to_string();
        assert!(error.contains("built-in power profile"), "{error}");
        fs::write(&profiles, "PROFILE_INDEX(NAME)\n 0 BOOTUP_DEFAULT*:").unwrap();
        fs::write(d.join("hwmon/hwmon0/pwm1_enable"), "1").unwrap();
        let error = Trial::acquire(d, Q2, None).err().unwrap().to_string();
        assert!(error.contains("automatic fan control"), "{error}");
    }

    #[test]
    fn reference_steps_stop_at_the_trial_cap() {
        let tmp = tempfile::tempdir().unwrap();
        let d = tmp.path();
        let original = fixture(d);
        let mut trial = Trial::acquire(d, Q2, None).unwrap();
        assert!(trial.set(d, Q2, [0, MAX_STEPS + 1, 0, 0, 0], None).is_err());
        assert_eq!(fs::read(d.join("pp_table")).unwrap(), original);
        let refs = trial.set(d, Q2, [0, MAX_STEPS, 0, 0, 0], None).unwrap();
        assert_eq!(refs[1], Q2[1] - 25 * u16::from(MAX_STEPS));
        // A daemon restart at the deepest step must still accept the recovery image.
        trial.validate_recovery_image().unwrap();
        trial.restore(d, false).unwrap();
        assert_eq!(fs::read(d.join("pp_table")).unwrap(), original);
    }

    #[test]
    fn external_core_change_restores_owned_table_and_keeps_the_new_core() {
        let tmp = tempfile::tempdir().unwrap();
        let d = tmp.path();
        let original = fixture(d);
        let mut trial = Trial::acquire(d, Q2, Some(2491)).unwrap();
        use_simulated_clock(&mut trial);
        trial
            .set(d, Q2, [0, 1, 1, 1, 1], Some((2491, 2541)))
            .unwrap();
        simulate_clock(d, 2550).unwrap();
        assert!(trial.restore(d, false).unwrap_err().is::<ControlChanged>());
        assert_eq!(fs::read(d.join("pp_table")).unwrap(), original);
        assert_eq!(read_table(d).unwrap().sclk_max_mhz, Some(2550));
        // The adopted controls now match, so a later cleanup has nothing left to do.
        trial.restore(d, false).unwrap();
        assert_eq!(read_table(d).unwrap().sclk_max_mhz, Some(2550));
    }

    #[test]
    fn external_power_cap_keeps_cap_and_restores_owned_core_and_table() {
        let tmp = tempfile::tempdir().unwrap();
        let d = tmp.path();
        let original = fixture(d);
        let mut trial = Trial::acquire(d, Q2, Some(2491)).unwrap();
        use_simulated_clock(&mut trial);
        trial
            .set(d, Q2, [0, 1, 1, 1, 1], Some((2491, 2541)))
            .unwrap();
        let cap = d.join("hwmon/hwmon0/power1_cap");
        fs::write(&cap, "95000000").unwrap();
        assert!(trial.restore(d, false).unwrap_err().is::<ControlChanged>());
        assert_eq!(fs::read_to_string(cap).unwrap(), "95000000");
        assert_eq!(read_table(d).unwrap().sclk_max_mhz, Some(2491));
        assert_eq!(fs::read(d.join("pp_table")).unwrap(), original);
    }

    #[test]
    fn unrelated_external_controls_do_not_leave_the_trial_table_live() {
        let tmp = tempfile::tempdir().unwrap();
        let d = tmp.path();
        let original = fixture(d);
        let mut trial = Trial::acquire(d, Q2, Some(2491)).unwrap();
        use_simulated_clock(&mut trial);
        trial
            .set(d, Q2, [0, 1, 1, 1, 1], Some((2491, 2541)))
            .unwrap();
        // For example GameMode or power-profiles-daemon during the workload.
        fs::write(d.join("power_dpm_force_performance_level"), "high").unwrap();
        fs::write(
            d.join("pp_power_profile_mode"),
            "PROFILE_INDEX(NAME)\n 0 BOOTUP_DEFAULT:\n 1 3D_FULL_SCREEN*:",
        )
        .unwrap();
        let error = trial.restore(d, false).unwrap_err();
        assert!(error.is::<ControlChanged>());
        assert!(error.to_string().contains("new controls preserved"));
        assert_eq!(fs::read(d.join("pp_table")).unwrap(), original);
        assert_eq!(read_table(d).unwrap().sclk_max_mhz, Some(2491));
        assert_eq!(
            fs::read_to_string(d.join("power_dpm_force_performance_level")).unwrap(),
            "high"
        );
        assert!(!trial.pending_recovery());
        trial.restore(d, false).unwrap();
    }

    #[test]
    fn manual_fan_or_dpm_owner_keeps_the_trial_table_for_a_reboot() {
        for (attr, value) in [
            ("hwmon/hwmon0/pwm1_enable", "1"),
            ("power_dpm_force_performance_level", "manual"),
        ] {
            let tmp = tempfile::tempdir().unwrap();
            let d = tmp.path();
            fixture(d);
            let mut trial = Trial::acquire(d, Q2, None).unwrap();
            let refs = trial.set(d, Q2, [0, 0, 1, 0, 0], None).unwrap();
            fs::write(d.join(attr), value).unwrap();
            assert!(trial.restore(d, false).unwrap_err().is::<ControlChanged>());
            assert_eq!(decode(&fs::read(d.join("pp_table")).unwrap()), Some(refs));
            assert_eq!(fs::read_to_string(d.join(attr)).unwrap(), value);
        }
    }

    #[test]
    fn clock_reset_to_acquired_baseline_restores_the_exact_owned_table() {
        for unreadable_cap in [false, true] {
            let tmp = tempfile::tempdir().unwrap();
            let d = tmp.path();
            let original = fixture(d);
            let mut trial = Trial::acquire(d, Q2, Some(2491)).unwrap();
            use_simulated_clock(&mut trial);
            trial
                .set(d, Q2, [0, 1, 1, 1, 1], Some((2491, 2541)))
                .unwrap();
            simulate_clock(d, 2491).unwrap();
            if unreadable_cap {
                let cap = d.join("hwmon/hwmon0/power1_cap");
                fs::write(&cap, "unreadable").unwrap();
                let error = trial.restore(d, false).unwrap_err();
                assert!(error.to_string().contains("cannot be verified"));
                assert_eq!(fs::read_to_string(cap).unwrap(), "unreadable");
            } else {
                trial.restore(d, false).unwrap();
            }
            assert_eq!(fs::read(d.join("pp_table")).unwrap(), original);
            assert_eq!(read_table(d).unwrap().sclk_max_mhz, Some(2491));
        }
    }

    #[test]
    fn one_changed_reference_keeps_all_other_bytes_and_restores_exact_image() {
        let root = tempfile::tempdir().unwrap();
        let d = root.path();
        let original = fixture(d);
        let mut trial = Trial::acquire(d, Q2, None).unwrap();
        assert_eq!(trial.set(d, Q2, [0; 5], None).unwrap(), Q2);
        let next = trial.set(d, Q2, [0, 0, 2, 0, 0], None).unwrap();
        assert_eq!(next, [3000, 3400, 3750, 4200, 4800]);
        let mut intended = original.clone();
        intended[REF_START + 4..REF_START + 6].copy_from_slice(&3750u16.to_le_bytes());
        assert_eq!(fs::read(d.join("pp_table")).unwrap(), intended);
        assert!(trial.set(d, Q2, [0; 5], None).is_err());
        assert!(trial
            .set(d, next, [0, 0, MAX_STEPS + 1, 0, 0], None)
            .is_err());
        intended[999] ^= 1;
        fs::write(d.join("pp_table"), &intended).unwrap();
        assert!(trial
            .set(d, next, [0; 5], None)
            .unwrap_err()
            .is::<ControlChanged>());
        assert!(trial.restore(d, false).unwrap_err().is::<ControlChanged>());
        assert_eq!(fs::read(d.join("pp_table")).unwrap(), intended);
        intended[999] ^= 1;
        fs::write(d.join("pp_table"), intended).unwrap();
        trial.restore(d, false).unwrap();
        assert_eq!(fs::read(d.join("pp_table")).unwrap(), original);
        fs::write(d.join("revision"), "0xc7").unwrap();
        assert!(Trial::acquire(d, Q2, None).is_err());
    }

    #[test]
    fn failed_firmware_reset_with_cached_bytes_requires_real_restore() {
        let root = tempfile::tempdir().unwrap();
        let d = root.path();
        let original = fixture(d);
        let cap = d.join("hwmon/hwmon0/power1_cap");
        let mut trial = Trial::acquire(d, Q2, None).unwrap();
        let mut next = original.clone();
        next[REF_START..REF_START + 2].copy_from_slice(&2975u16.to_le_bytes());
        let failed_upload = |path: &Path, bytes: &[u8]| -> Result<()> {
            write_table(path, bytes)?;
            fs::write(&cap, "110000000")?;
            bail!("injected SMU reset failure after kernel cached the table")
        };
        assert!(trial
            .upload(d, original.clone(), next.clone(), failed_upload)
            .is_err());
        assert!(trial.set(d, decode(&next).unwrap(), [0; 5], None).is_err());
        assert!(trial
            .upload(d, next, original.clone(), failed_upload)
            .is_err());
        assert_eq!(fs::read(d.join("pp_table")).unwrap(), original);
        assert!(trial.previous.is_some());
        trial.restore(d, false).unwrap();
        assert!(trial.previous.is_none());
        assert_eq!(fs::read_to_string(cap).unwrap(), "100000000");
        fs::write(d.join("power_dpm_force_performance_level"), "manual").unwrap();
        assert!(Trial::acquire(d, Q2, None).is_err());
    }
}
