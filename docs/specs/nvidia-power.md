# Spec: `nvidia-power` module (NVIDIA driver power options)

Parent spec: `docs/specs/ubuntu-tweak-cli.md` (*Modules*, *Service modules*, *Coverage*). Kind `system`, root, one Python
script `modules/nvidia-power/nvidia-power` on the shared scaffolding (`ubuntu_tweaks/module_script.py`). Off by default
(`enabled = false`): it is hardware specific, the machine overlay enables it.

## Why (evidence)

The module reproduces the one-off root script `/tmp/fix-nvidia-rtd3.sh` (gone with the tmpfs). It was recovered from
the OMP session `~/.omp/agent/sessions/-tmp/2026-10-09T16-50-20-342Z_01a12192-a236-73fa-bf7e-c5dcde816fb3.jsonl`
(the `write` tool call that created it), and `~/.zsh_history` holds the line `sudo /tmp/fix-nvidia-rtd3.sh`.
Its exact content:

```sh
#!/bin/sh
# RTX 3060 Laptop on MSI GL66 fails to wake from runtime D3 (NVRM: failed to wait for GFW_BOOT),
# killing the NVIDIA-wired HDMI port. Disable runtime D3. Same filename in /etc shadows
# /usr/lib/modprobe.d/nvidia-runtimepm.conf.
set -eu
cat > /etc/modprobe.d/nvidia-runtimepm.conf <<'EOF'
# Runtime D3 disabled: GPU fails GFW_BOOT on resume from D3 on this laptop.
options nvidia "NVreg_DynamicPowerManagement=0x00"
EOF
update-initramfs -u -k all
```

Findings that shape the module:

- The script was written for the **old laptop** (MSI GL66, RTX 3060 Laptop, driver 595.91/595.99), not for this PC.
  On this PC (RTX 4060 AD107 at `0000:05:00.0`, `nvidia-driver-595-open`) none of its effects exist:
  `/etc/modprobe.d/` has no `nvidia-runtimepm.conf` and `/usr/lib/modprobe.d/` has no `nvidia-runtimepm.conf` either;
  `/proc/driver/nvidia/params` shows `DynamicPowerManagement: 3` (the driver default), and the PCI device's
  `power/control` is `auto`.
- The recovered script touched no udev rule, no `PreserveVideoMemoryAllocations` and no `TemporaryFilePath`. Those two
  are already set by the **package** file `/etc/modprobe.d/nvidia-graphics-drivers-kms.conf`
  (`NVreg_PreserveVideoMemoryAllocations=1`, `NVreg_TemporaryFilePath=/var`, `nvidia_drm modeset=1`), and the live
  `/proc/driver/nvidia/params` shows `PreserveVideoMemoryAllocations: 1`. The units `nvidia-suspend`,
  `nvidia-hibernate`, `nvidia-resume` are `enabled` here.
- So `dynamic_power = "off"` (`0x00`) is the recovered value and the default; the other options and the udev rule are
  the module's own generalisation, as the ticket asked. Whether this PC wants `off` is the owner's decision in the
  machine overlay (nothing here shows the 4060 has the laptop's GFW_BOOT failure).

## What it does

| File | Content |
|---|---|
| `/etc/modprobe.d/nvidia-zz-ubuntu-tweaks.conf` | `options nvidia NVreg_DynamicPowerManagement=<0x00\|0x01\|0x02>`, `NVreg_PreserveVideoMemoryAllocations=<1\|0>`, and with preservation `NVreg_TemporaryFilePath=<path>` |
| `/etc/udev/rules.d/80-ubuntu-tweaks-nvidia-pm.rules` | only with `runtime_pm_udev = true`: sets `power/control` of PCI vendor `0x10de` class `0x03xxxx` devices to `on` (when `dynamic_power = "off"`) or `auto` |
| systemd | with `preserve_video_memory = true`: `nvidia-suspend`, `nvidia-hibernate`, `nvidia-resume` services enabled |

The package-owned `nvidia-graphics-drivers-kms.conf` is **never edited**. The module writes a drop-in of its own.

**Precedence.** `modprobe` reads every `*.conf` of `/etc/modprobe.d`, `/run/modprobe.d`, `/usr/local/lib/modprobe.d`,
`/usr/lib/modprobe.d` and `/lib/modprobe.d` **sorted by file name** (a name in an earlier directory shadows the same
name in a later one), merges the `options` lines, and for a parameter given twice the **last** value wins. The drop-in
is therefore named `nvidia-zz-ubuntu-tweaks.conf`: it sorts after `nvidia-graphics-drivers-kms.conf` and
`nvidia-runtimepm.conf`, so its values beat the package's. A file that sorts **after** the drop-in and sets a managed
parameter to a different value would silently win, so that is a failing `manual` fact (`check` exit 3, `plan` says
`needs manual`, `install` writes everything it can and then exits 10 naming the file); the module never edits the other
file. Files that sort earlier, and equal values, are irrelevant; values compare as integers when both parse (`0`, `00` and `0x00` are the same value), as strings otherwise. `/lib` is skipped when it is `/usr/lib` (merged-/usr).
After a reboot verify with `grep -i 'DynamicPower\|Preserve\|TemporaryFile' /proc/driver/nvidia/params`.

## Options

```toml
[modules.nvidia-power]
enabled = true
dynamic_power = "off"            # "off" (0x00, default: recovered value) | "coarse" (0x01) | "fine" (0x02)
preserve_video_memory = true     # default true: NVreg_PreserveVideoMemoryAllocations + the three sleep services
temporary_file_path = "/var"     # default "/var"; absolute path, only used with preserve_video_memory
runtime_pm_udev = false          # default false: write the udev rule
```

An unknown option, a wrong type (a list or table for `dynamic_power` included) or an invalid value is exit 1 naming `[modules.nvidia-power]`.
`preserve_video_memory = false` writes `NVreg_PreserveVideoMemoryAllocations=0` and leaves the services as they are.
Turning `runtime_pm_udev` off later removes the rule file only when it carries the module's marker line; a foreign file of
that name is left alone and `status` says so (`... is not the module's file: left alone, not removed`).

## Reboot, initramfs, running GPU

- After any write `plan` and `install` say: reboot (or reload the nvidia driver) for the options to take effect. The module
  **never** reloads the driver, runs `modprobe -r`, `nvidia-smi`, touches `/sys/.../power/control` or the running GPU
  (the udev rule is applied by udev on the next `add`/`bind`, e.g. at boot).
- `status` compares `NVreg_DynamicPowerManagement` in `/proc/driver/nvidia/params` with the wanted value as an
  informational line (`running driver has 3; the wanted 0 applies after a reboot`); it is never drift because `install` cannot fix it.
- The initramfs is **not touched**. The old script ran `update-initramfs -u -k all`; an owner command, only needed if the
  options must be inside the initramfs too: `sudo update-initramfs -u -k all`.
- After a **full power-off** (shutdown, wait 10 s) rather than a plain reboot is how the old session advised recovering a
  GPU that was already stuck (`GPU requires reset`).

## Behaviour of `install`

1. Precondition with `preserve_video_memory = true`: the three units exist (`systemctl is-enabled` does not say
   `not-found`) and are not masked (`sudo systemctl unmask <unit>` is the owner's step); otherwise exit 10 `needs manual: install the NVIDIA driver package ...`, nothing written.
2. Each differing file is replaced atomically; a file that is not the module's own (no marker line) is copied to
   `/var/backups/ubuntu-tweaks/nvidia-power/<UTC timestamp>/` first.
3. `systemctl enable` for the units that are not enabled. Nothing else is run.
4. Idempotent: a second run prints `nothing to change`, writes nothing and calls no `systemctl enable`.

## Commands and facts

`check` (0 / 3), `status`, `plan` (`--dry-run`, unified diffs, enable line, notes), `install` as for the other service
modules. Facts in order: the modprobe drop-in equals the declared text; the udev rule equals the declared text (or is
absent); each sleep service is enabled; no later-sorting modprobe file overrides a managed option (`manual`); (informational) the running
driver's value.

## Staging and tests

`NVIDIA_POWER_ROOT=DIR` stages every path below `DIR`; `systemctl` is a stateful double on `PATH`. Tests:
`modules/nvidia-power/tests/test_nvidia_power.py` (26): defaults equal the recovered content, idempotence, no systemd call
beyond `is-enabled`/`enable`, the three levels and the udev rule, preserve off, custom path, rule removal only for own
file, drift 3, disabled unit, backup of a foreign file, package file untouched and the drop-in sorting after it, later-sorting overrides as manual drift, `/run` and `/usr/local/lib` dirs, shadowed names, merged-/usr, masked unit, running-driver
comparison, read-only `plan`, needs-manual with the units missing, bad options. Run: `python3 -B -m unittest discover
-s modules/nvidia-power/tests`.

## Coverage

Both written files are `tracked` (module.toml).

## What only a real root can verify

`ubuntu-tweak apply --dry-run --only nvidia-power`, then in a terminal `--commit`; after the reboot
`grep -i 'DynamicPower\|Preserve\|TemporaryFile' /proc/driver/nvidia/params` shows the wanted values (and which file won
for a parameter the package also sets); `systemctl is-enabled nvidia-suspend nvidia-hibernate nvidia-resume`; with
`runtime_pm_udev`, `cat /sys/bus/pci/devices/0000:05:00.0/power/control`; `journalctl -k -b | grep -i GFW_BOOT` is empty.

## Opt in

`machine.toml` (the PC with the RTX 4060): `[modules.nvidia-power] enabled = true` plus the options above. Leave
`dynamic_power` out only if the laptop's `off` is wanted; the driver's own default on this PC is `3` (not set by any file).
