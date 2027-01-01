# Spec: `fstrim-daily` module (fstrim.timer once a day)

Ticket #328. Parent spec: `docs/specs/ubuntu-tweak-cli.md` (*Service modules*). Kind `system`, root, no options, one
Python script `modules/fstrim-daily/fstrim-daily`.

## Why

Ubuntu runs `fstrim.timer` weekly. A nearly full SSD slows down within days without TRIM: one machine, 98 % full and
last trimmed four days earlier, waited 1035 ms per write, and 47 ms right after `fstrim -v /`.

## Facts and install

| Fact | Checked by |
|---|---|
| `/etc/systemd/system/fstrim.timer.d/00-daily.conf` equals the rendered text (`OnCalendar=` reset, `OnCalendar=daily`, `Persistent=true`), mode 644 in a directory of mode 755 | file read |
| the loaded timer starts `fstrim.service`, carries the `daily` calendar, is persistent, enabled and active, and needs no daemon-reload | `systemctl show fstrim.timer` |

`install` (as root) does nothing when both facts hold. Else it writes the file (it is the module's own: rewritten, never
merged or backed up), runs `systemctl daemon-reload`, `enable` and `restart fstrim.timer`, and fails when a fact is
still unmet. Because the timer is persistent, the restart may start one trim right away (within the vendor's randomized
delay).

## Scope

An Ubuntu host. Not containers: the vendor timer has `ConditionVirtualization=!container` and trimming is the host's
job, so disable the module there. The file is `00-` so that its reset clears only the vendor's `weekly`: triggers that
another drop-in adds are left alone; one that replaces the `daily`
calendar (even with a more frequent one) or turns `Persistent` off shows as drift, which `install` reports and does not
remove.

## Tests

`modules/fstrim-daily/tests` run the check and the converge step against a fake `systemctl` and a temporary root.
