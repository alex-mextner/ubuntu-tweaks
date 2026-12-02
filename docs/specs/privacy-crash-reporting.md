# Spec: the `privacy-crash-reporting` module

Source of truth for `modules/privacy-crash-reporting/`. Expresses "Ubuntu's crash upload is disabled" as a declared
state (ticket #178). **Opt-in, off everywhere**: the module's default is `enabled = false`, and no profile enables it
until its owner decides; a machine opts in with `[modules.privacy-crash-reporting] enabled = true`.

## Contract

`kind = "system"`, `root = true`; the checker protocol of `ubuntu-tweak-cli.md` (*Source kinds*): `privacy-crash-reporting
check|status|plan|install` (exit 0 satisfied, 3 drift). `check`, `status` and `plan` are read-only and need no root;
`install` runs through sudo only with `apply --commit`.

| Fact | Read with |
|---|---|
| `whoopsie.path` and `whoopsie.service` are masked | `systemctl is-enabled` says `masked` (persistent: `/etc/systemd/system/<unit>` -> `/dev/null`), or the unit does not exist (`not-found`, satisfied). `disabled`, `static`, `indirect`, `generated`, `transient`, `enabled*`, `masked-runtime` are drift |
| neither unit is running | `systemctl is-active` (`active`, `activating`, `reloading` are drift) |
| `/etc/default/apport` has `enabled=0` (only with `apport = true`) | file read, the last `enabled=` line decides |

`whoopsie.path` is what starts whoopsie when a crash report appears, and `whoopsie.service` is `static` (it has no
`[Install]` section), so disabling the *service* alone changes nothing: both units are handled.

Install, per unit that is not yet masked and stopped (a unit that does not exist is left alone): `systemctl unmask
--runtime <unit>` first when the answer is `masked-runtime` (a runtime mask hides what lies beneath it); then
`systemctl disable --now <unit>` when the unit is enabled or running (this removes the `[Install]` links cleanly and
stops it), `systemctl disable --runtime <unit>` when an enablement under `/run` remains; then `systemctl mask <unit>`.
A unit that is already masked but running only gets `systemctl stop <unit>`. With the option, the last `enabled=` line of
`/etc/default/apport` becomes `enabled=0` (a missing line or file is added; other lines and comments are kept).

## Decision: mask, not just disable (ticket #196)

`apport-autoreport.service` (triggered by apport's autoreport timer and path units) has `Wants=whoopsie.path`. A
`Wants=` starts a unit that is merely disabled, and a `static` service is started by its path unit, so a disabled
whoopsie could come back between two `apply` runs and upload crash reports until the next one. A masked unit cannot be
started by anything (not by `Wants=`, nor by a dependency, nor by hand), so the module now **masks** both units. The
module is opt-in, so the stronger change is the owner's explicit choice when they set `enabled = true`.

How this fits the reconciliation model:

- *Drift.* `status` / `check` read `is-enabled`: a mask removed behind the module's back (`systemctl unmask`, a
  package reinstall that re-enables the units) shows as `whoopsie.path is masked ... is-enabled says disabled`, and the
  next `apply --commit` masks it again. Masked units are not a mismatch for `ubuntu-tweak coverage`: the two links
  under `/etc/systemd/system` are `tracked` by this module.
- *Undo.* The engine never uninstalls: disabling the module stops managing, it does not reverse (*Modules* in
  `ubuntu-tweak-cli.md`). A mask stays until the owner removes it: `sudo systemctl unmask whoopsie.path whoopsie.service`
  (add `systemctl enable --now whoopsie.path` to resume uploads). The package's own upgrades keep the mask, because it
  is a file in `/etc` that the package does not own.
- *Absent units.* A machine without the `whoopsie` package has nothing to mask and is satisfied; installing the package
  later is drift (`is-enabled` says `enabled`) and the next run masks it.

## Options (`[modules.privacy-crash-reporting]`)

| Option | Default | Meaning |
|---|---|---|
| `apport` | `false` | also disable apport (`enabled=0`). Off by default: apport only writes reports to `/var/crash`; whoopsie is what uploads them |

A systemctl query that fails (no systemctl, a timeout, a refused call, an answer outside systemd's words) is an error with exit 1 naming the unit, never a pass. Any other option is refused (exit 1). `PRIVACY_CRASH_REPORTING_ROOT=DIR` prefixes `/etc/default/apport` for tests;
`systemctl` is found on `PATH`, so tests put a fake one first.

## Coverage

`/etc/default/apport` is `tracked` by this module's manifest.
