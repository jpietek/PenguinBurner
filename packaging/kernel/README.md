# Experimental AMDGPU voltage-curve boundaries

The optional [kernel patch](amdgpu-vddgfx-boundaries.patch) exposes six firmware voltage offsets across five intervals. It targets Navi 48 PCI device `1002:7550` and Navi 31 `1002:744c`. On an eligible device the driver publishes `/sys/class/drm/card*/device/pp_od_vddgfx_boundaries` when OverDrive is enabled and each firmware boundary has a writable range. The RX 6600 XT uses a separate Navi 23 interface.

Each row contains the boundary index, firmware readback in mV, minimum mV and maximum mV. A root write compares six expected offsets and replaces all six under the driver's power-management mutex. The firmware transfer and readback use the existing OverDrive table. EAGAIN, EBUSY and ERANGE mean nothing was written. Any failure after the upload starts returns EIO, and the caller must read the six offsets again to learn the firmware state. The patch documents the full file format in the kernel's AMDGPU thermal documentation. The interface supplies no frequency coordinates for individual boundaries.

Upstream AMDGPU changed the SMU13 interface to a global offset in 2023. A successful six-value readback on the patched kernel verifies the programmed firmware table. Physical testing at multiple clock ranges is still needed to establish how each board uses those entries. [Upstream SMU13 change](https://github.com/torvalds/linux/commit/e835bc2628d35c8ef08e0556db6bdee801625ea5)

## Fedora 44 source RPM

The patch was checked against Fedora's `kernel-7.3.6-200.fc44` source RPM, including its distribution patches. Its four affected C objects compiled using Fedora's x86_64 configuration normalized with `olddefconfig` for the local toolchain. A separately named source RPM was built. Binary RPM packaging, boot and physical GPU behavior still require verification. Use a matching current source RPM and repeat the checks when updating Fedora or changing kernel versions. The later change that returns EIO after a started upload was only checked to apply to `smu_cmn.c`; repeat the object build for it. [Fedora source RPM](https://kojipkgs.fedoraproject.org/packages/kernel/7.3.6/200.fc44/src/kernel-7.3.6-200.fc44.src.rpm)

From the PenguinBurner checkout on a machine with `rpm-build`, `rpm2cpio`, `cpio` and `curl`, use a fresh Bash shell to prepare the pinned source RPM in an empty build directory. The kernel spec already applies its reserved `linux-kernel-test.patch` after the distribution patches. The separate build ID distinguishes the experimental RPMs from Fedora's kernels.

```bash
set -euo pipefail
pb_patch=$(realpath packaging/kernel/amdgpu-vddgfx-boundaries.patch)
pb_kernel_build=$(mktemp -d)
cd "$pb_kernel_build"
mkdir sources specs out
curl -fLo kernel.src.rpm \
  https://kojipkgs.fedoraproject.org/packages/kernel/7.3.6/200.fc44/src/kernel-7.3.6-200.fc44.src.rpm
echo '520d423f02999081b8d75f3bd881d95b4b05cfc1e37686ee69223700ac5ae83d  kernel.src.rpm' | sha256sum -c -
(cd sources && rpm2cpio ../kernel.src.rpm | cpio -id --quiet)
test ! -s sources/linux-kernel-test.patch
cp "$pb_patch" sources/linux-kernel-test.patch
sed 's/^# define buildid .local$/%define buildid .pbzones/' sources/kernel.spec > specs/kernel.spec
grep -Fx '%define buildid .pbzones' specs/kernel.spec
rpmbuild -bs --define "_topdir $PWD" --define "_sourcedir $PWD/sources" \
  --define "_specdir $PWD/specs" --define "_srcrpmdir $PWD/out" \
  --define 'dist .fc44' --define 'fedora 44' specs/kernel.spec
```

A configured Fedora Mock builder can rebuild that SRPM into binary packages.

```bash
mock -r fedora-44-x86_64 --with baseonly --rebuild out/kernel-7.3.6-200.pbzones.fc44.src.rpm
```

## Upstream object check

The same patch applies to upstream Linux 7.4-rc5 at commit `fe6ff8d5d675c01793b9f051d16055dd4aa75244`. In a clean checkout of that revision, set `pb_patch` to the absolute patch path and run the following. [Upstream source](https://github.com/torvalds/linux/tree/fe6ff8d5d675c01793b9f051d16055dd4aa75244)

```bash
git apply --check "$pb_patch" && git apply "$pb_patch"
scripts/checkpatch.pl --no-tree --no-signoff "$pb_patch"
pb_build_dir=$(mktemp -d)
make O="$pb_build_dir" x86_64_defconfig
scripts/config --file "$pb_build_dir/.config" -e DRM -e PCI -e DRM_AMDGPU
make O="$pb_build_dir" olddefconfig
pb_pm=drivers/gpu/drm/amd/amdgpu/../pm
make O="$pb_build_dir" -j"$(nproc)" "$pb_pm/amdgpu_pm.o" \
  "$pb_pm/swsmu/smu_cmn.o" "$pb_pm/swsmu/smu13/smu_v13_0_0_ppt.o" \
  "$pb_pm/swsmu/smu14/smu_v14_0_2_ppt.o"
```
