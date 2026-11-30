//! Temporary Navi 23 per-part DFLL reference trials. The driver accepts one
//! complete PowerPlay table per write and may cache it even if the SMU reset fails.
use super::{read_table, read_trimmed, ControlChanged, ScanSettings, OD};
use anyhow::{bail, ensure, Context, Result};
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};

const REF_START: usize = 0x382;
pub type References = [u16; 5];

pub fn decode(table: &[u8]) -> Option<References> {
    // ATOM 18.0, outer revision 2, SMU payload at 802, format 0x83, revision 6.
    if table.len() != 2470
        || table[..7] != [0xa6, 9, 18, 0, 2, 0x22, 3]
        || table[15..17] != [0x83, 0]
        || table[802..806] != 6u32.to_le_bytes()
        || table[0x734] != 3
    {
        return None;
    }
    let refs = std::array::from_fn(|i| {
        let start = REF_START + 2 * i;
        u16::from_le_bytes([table[start], table[start + 1]])
    });
    (refs[0] > 0 && refs.windows(2).all(|p| p[0] < p[1])).then_some(refs)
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

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Controls {
    pub clocks: ScanSettings,
    min_core: i32,
    mode: String,
    profile: u32,
    fan: u32,
    cap: u64,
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
            fan: read_trimmed(&hw.join("pwm1_enable"))?.parse()?,
            cap: read_trimmed(&hw.join("power1_cap"))?.parse()?,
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
        ensure!(
            self.mode == "auto" && self.profile == 0 && self.fan == 2
                && self.cap > 0 && self.cap == self.default_cap && self.clocks.offset_mv == 0,
            "Firmware reference trials require automatic performance and fan control, the default power profile and power cap, and a zero voltage offset"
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
            fs::write(&path, format!("s 0 {}\n", self.min_core))?;
            fs::write(
                &path,
                format!(
                    "s 1 {}\n",
                    self.clocks
                        .sclk_max_mhz
                        .context("missing captured core clock")?
                ),
            )?;
            fs::write(
                &path,
                format!(
                    "m 1 {}\n",
                    self.clocks
                        .mclk_max_mhz
                        .context("missing captured memory clock")?
                ),
            )?;
            fs::write(&path, format!("vo {}\n", self.clocks.offset_mv))?;
            fs::write(&path, "c\n")?;
        }
        let hw = hwmon(device)?;
        if read_trimmed(&hw.join("power1_cap"))?.parse::<u64>()? != self.cap {
            fs::write(hw.join("power1_cap"), self.cap.to_string())?;
        }
        if self.fan != observed.fan {
            fs::write(hw.join("pwm1_enable"), self.fan.to_string())?;
        }
        if self.mode != observed.mode {
            fs::write(device.join("power_dpm_force_performance_level"), &self.mode)?;
        }
        ensure!(
            Self::capture(device)? == *self,
            "Could not restore pre-trial GPU controls after PowerPlay reset"
        );
        Ok(())
    }
}

pub struct Trial {
    original: Vec<u8>,
    owned: Vec<u8>,
    // For an ambiguous sysfs failure either previous or attempted bytes can be visible.
    previous: Option<Vec<u8>>,
    controls: Controls,
    observed_after_reset: Option<Controls>,
}

impl Trial {
    pub fn acquire(device: &Path, expected: References) -> Result<Self> {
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
        Ok(Self {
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
        self.previous.is_some()
    }
    pub fn original_references(&self) -> References {
        decode(&self.original).expect("validated table")
    }
    fn precheck(&self, device: &Path) -> Result<Vec<u8>> {
        let live = fs::read(device.join("pp_table"))?;
        if live != self.owned && self.previous.as_ref() != Some(&live) {
            return Err(ControlChanged(
                "PowerPlay table changed externally; leaving this table intact",
            )
            .into());
        }
        let controls = Controls::capture(device)?;
        if controls != self.controls && self.observed_after_reset.as_ref() != Some(&controls) {
            return Err(ControlChanged(
                "GPU controls changed externally; leaving this configuration intact",
            )
            .into());
        }
        Ok(live)
    }

    fn upload(
        &mut self,
        device: &Path,
        live: Vec<u8>,
        desired: Vec<u8>,
        writer: impl FnOnce(&Path, &[u8]) -> Result<()>,
    ) -> Result<()> {
        if fs::read(device.join("pp_table"))? != live {
            return Err(
                ControlChanged("PowerPlay table changed before upload; leaving it intact").into(),
            );
        }
        self.previous = Some(live);
        self.owned = desired;
        let path = device.join("pp_table");
        let sent = writer(&path, &self.owned);
        self.observed_after_reset = Controls::capture(device).ok();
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
            }
            return Err(error);
        }
        ensure!(
            fs::read(device.join("pp_table"))? == self.owned,
            "PowerPlay readback changed during verification"
        );
        self.previous = None;
        self.observed_after_reset = None;
        Ok(())
    }

    pub fn set(
        &mut self,
        device: &Path,
        expected: References,
        steps: [u8; 5],
    ) -> Result<References> {
        ensure!(
            self.previous.is_none(),
            "Release and restore the pending PowerPlay trial before another change"
        );
        let live = self.precheck(device)?;
        ensure!(
            decode(&live) == Some(expected),
            "Firmware references changed since last read"
        );
        let mut next = self.original.clone();
        let original_refs = self.original_references();
        for (i, step) in steps.into_iter().enumerate() {
            ensure!(
                step <= 2,
                "Each reference allows 0, 1 or 2 steps of 6.25 mV"
            );
            let q2 = original_refs[i]
                .checked_sub(25 * u16::from(step))
                .context("Reference underflow")?;
            next[REF_START + 2 * i..REF_START + 2 * i + 2].copy_from_slice(&q2.to_le_bytes());
        }
        let references = decode(&next)
            .context("Steps must preserve positive strictly increasing reference voltages")?;
        if live != next {
            self.upload(device, live, next, write_table)?;
        }
        Ok(references)
    }

    pub fn restore(&mut self, device: &Path, lact: bool) -> Result<()> {
        let live = self.precheck(device)?;
        if self.previous.is_none() && live == self.original {
            return Ok(());
        }
        if lact {
            return Err(
                ControlChanged("LACT took control; leaving its PowerPlay table intact").into(),
            );
        }
        // Retrying the write even on identical cached bytes is necessary after an SMU error.
        self.upload(device, live, self.original.clone(), write_table)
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
        table[0x734] = 3;
        for (i, q2) in Q2.iter().enumerate() {
            table[REF_START + 2 * i..REF_START + 2 * i + 2].copy_from_slice(&q2.to_le_bytes());
        }
        fs::write(device.join("pp_table"), &table).unwrap();
        table
    }

    #[test]
    fn one_changed_reference_keeps_all_other_bytes_and_restores_exact_image() {
        let root = tempfile::tempdir().unwrap();
        let d = root.path();
        let original = fixture(d);
        let mut trial = Trial::acquire(d, Q2).unwrap();
        assert_eq!(trial.set(d, Q2, [0; 5]).unwrap(), Q2);
        let next = trial.set(d, Q2, [0, 0, 2, 0, 0]).unwrap();
        assert_eq!(next, [3000, 3400, 3750, 4200, 4800]);
        let mut intended = original.clone();
        intended[REF_START + 4..REF_START + 6].copy_from_slice(&3750u16.to_le_bytes());
        assert_eq!(fs::read(d.join("pp_table")).unwrap(), intended);
        assert!(trial.set(d, Q2, [0; 5]).is_err());
        assert!(trial.set(d, next, [0, 0, 3, 0, 0]).is_err());
        intended[999] ^= 1;
        fs::write(d.join("pp_table"), &intended).unwrap();
        assert!(trial
            .set(d, next, [0; 5])
            .unwrap_err()
            .is::<ControlChanged>());
        assert!(trial.restore(d, false).unwrap_err().is::<ControlChanged>());
        assert_eq!(fs::read(d.join("pp_table")).unwrap(), intended);
        intended[999] ^= 1;
        fs::write(d.join("pp_table"), intended).unwrap();
        trial.restore(d, false).unwrap();
        assert_eq!(fs::read(d.join("pp_table")).unwrap(), original);
        fs::write(d.join("revision"), "0xc7").unwrap();
        assert!(Trial::acquire(d, Q2).is_err());
    }

    #[test]
    fn failed_firmware_reset_with_cached_bytes_requires_real_restore() {
        let root = tempfile::tempdir().unwrap();
        let d = root.path();
        let original = fixture(d);
        let cap = d.join("hwmon/hwmon0/power1_cap");
        let mut trial = Trial::acquire(d, Q2).unwrap();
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
        assert!(trial.set(d, decode(&next).unwrap(), [0; 5]).is_err());
        assert!(trial
            .upload(d, next, original.clone(), failed_upload)
            .is_err());
        assert_eq!(fs::read(d.join("pp_table")).unwrap(), original);
        assert!(trial.previous.is_some());
        trial.restore(d, false).unwrap();
        assert!(trial.previous.is_none());
        assert_eq!(fs::read_to_string(cap).unwrap(), "100000000");
        fs::write(d.join("power_dpm_force_performance_level"), "manual").unwrap();
        assert!(Trial::acquire(d, Q2).is_err());
    }
}
