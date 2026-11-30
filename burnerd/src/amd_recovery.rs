//! Same-boot write-ahead records for explicitly leased Radeon settings.
use anyhow::{ensure, Context, Result};
use nix::fcntl::{Flock, FlockArg};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::fs::{self, File, OpenOptions};
use std::io;
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::sync::Arc;

use crate::gpu::amdgpu;

pub fn directory(driver: &Path) -> PathBuf {
    #[cfg(test)]
    if driver != Path::new(amdgpu::DRIVER) {
        return driver.join(".scan-recovery");
    }
    let _ = driver;
    let uid = nix::unistd::geteuid();
    if uid.is_root() {
        PathBuf::from("/run/penguin-burnerd-amd-recovery")
    } else {
        // Foreground, unprivileged daemon. Never use a user's runtime directory as root.
        std::env::var_os("XDG_RUNTIME_DIR")
            .map_or_else(|| PathBuf::from(format!("/run/user/{uid}")), PathBuf::from)
            .join("penguin-burnerd-amd-recovery")
    }
}

fn private_directory(path: &Path) -> Result<()> {
    match fs::DirBuilder::new().mode(0o700).create(path) {
        Ok(()) => (),
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => (),
        Err(e) => return Err(e.into()),
    }
    let m = path.symlink_metadata()?;
    ensure!(
        m.is_dir() && m.uid() == nix::unistd::geteuid().as_raw() && m.mode() & 0o077 == 0,
        "Unsafe Radeon recovery directory {}",
        path.display()
    );
    Ok(())
}

#[derive(Serialize, Deserialize, PartialEq, Eq)]
struct Identity {
    boot: String,
    dev: u64,
    ino: u64,
    ids: Vec<Option<String>>,
}

impl Identity {
    fn capture(device: &File) -> Result<Self> {
        use std::os::fd::AsRawFd;
        let dir = PathBuf::from(format!("/proc/self/fd/{}", device.as_raw_fd()));
        let m = device.metadata()?;
        let ids = [
            "vendor",
            "device",
            "revision",
            "subsystem_vendor",
            "subsystem_device",
            "unique_id",
            "vbios_version",
        ]
        .map(|name| -> io::Result<_> {
            match fs::read_to_string(dir.join(name)) {
                Ok(value) => Ok(Some(value.trim().to_owned())),
                Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
                Err(e) => Err(e),
            }
        })
        .into_iter()
        .collect::<io::Result<Vec<_>>>()?;
        ensure!(
            ids[0].as_deref() == Some("0x1002") && ids[1].is_some(),
            "Radeon recovery needs a board identity"
        );
        Ok(Self {
            boot: fs::read_to_string("/proc/sys/kernel/random/boot_id")?,
            dev: m.dev(),
            ino: m.ino(),
            ids,
        })
    }
}

#[derive(Serialize, Deserialize)]
struct Image<T> {
    version: u8,
    board: Identity,
    kind: String,
    state: T,
}

pub struct Record {
    path: PathBuf,
    board: Identity,
    _lock: Flock<File>,
}

impl Record {
    pub fn lock(directory: &Path, bdf: &str, device: &File) -> Result<Arc<Self>> {
        ensure!(amdgpu::valid_bdf(bdf), "Invalid Radeon recovery BDF");
        private_directory(directory)?;
        let file = OpenOptions::new()
            .create(true)
            .truncate(false)
            .mode(0o600)
            .read(true)
            .write(true)
            .custom_flags(libc::O_NOFOLLOW)
            .open(directory.join(format!("{bdf}.lock")))?;
        let lock = Flock::lock(file, FlockArg::LockExclusiveNonblock)
            .map_err(|(_, e)| anyhow::anyhow!("Another daemon owns Radeon {bdf}: {e}"))?;
        Ok(Arc::new(Self {
            path: directory.join(format!("{bdf}.json")),
            board: Identity::capture(device)?,
            _lock: lock,
        }))
    }

    pub fn require_clear(&self) -> Result<()> {
        ensure!(
            !self.path.try_exists()?,
            "A previous Radeon scan on this board still needs recovery"
        );
        Ok(())
    }

    pub fn write(&self, kind: &str, state: impl Serialize) -> Result<()> {
        let directory = self.path.parent().context("missing recovery directory")?;
        let mut file = tempfile::NamedTempFile::new_in(directory)?;
        // Serialize original/previous/attempted values before issuing the kernel write.
        serde_json::to_writer(
            &mut file,
            &serde_json::json!({"version":1,"board":self.board,"kind":kind,"state":state}),
        )?;
        file.as_file().sync_all()?;
        file.persist(&self.path)?;
        File::open(directory)?.sync_all()?;
        Ok(())
    }

    pub fn load(&self) -> Result<Option<(String, Value)>> {
        let file = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW)
            .open(&self.path)?;
        let m = file.metadata()?;
        ensure!(
            m.is_file()
                && m.uid() == nix::unistd::geteuid().as_raw()
                && m.mode() & 0o077 == 0
                && m.len() <= 150_000,
            "Invalid Radeon recovery record"
        );
        let record: Image<Value> = serde_json::from_reader(file)?;
        ensure!(record.version == 1, "Unknown Radeon recovery version");
        Ok((record.board == self.board).then_some((record.kind, record.state)))
    }

    pub fn clear(&self) -> Result<()> {
        match fs::remove_file(&self.path) {
            Ok(()) => {
                File::open(self.path.parent().context("missing recovery directory")?)?.sync_all()?
            }
            Err(e) if e.kind() == io::ErrorKind::NotFound => (),
            Err(e) => return Err(e.into()),
        }
        Ok(())
    }
}
