# error-intercept: the journal source

Status: the source, rules and unit are implemented and tested (ticket ubuntu-tweaks#168). Wiring is the module's
job (ticket #169): its `error-intercept journal` command calls `journal_source.main(publish)` with the publisher
that wraps `agent-sub publish`, and its installer renders `@MODULE@` in the unit. Part of the `error-intercept`
module; the design contract is `docs/specs/2026-11-01-event-subscriptions.md` in agent-tools, section
"ubuntu-tweaks error-intercept", source 3.

The journal source is the third net under the apport ingester (crash reports) and the shell extension (error
windows): it catches the errors that never become a report or a window. It reads the journal, picks out the
lines that mean "something broke" (a gnome-shell `JS ERROR`, an extension that failed, a kernel `segfault at`
line), and publishes each one as an event on the `errors` topic. The subscribed agent repairs it; if nobody is
subscribed the library starts an agent. This source decides **what is an error**; delivery, dedup across hours,
spawning and escalation belong to the library (`agent-sub`).

## Pieces

| File | Role |
|---|---|
| `error_intercept/journal_rules.py` | Pure: decode a journal entry, match it against the rules, normalise the key, mask secrets. |
| `error_intercept/journal_source.py` | The program: followers, the engine (collapse, rate limit, retry), cursor, stop switch, CLI. |
| `data/journal-rules.json` | Shipped default rules. |
| `units/error-intercept-journal.service` | User unit. `@MODULE@` is replaced by the installer. |

Entry point: `journal_source.main(publish, *, argv=None, runner=..., clock=..., sleep=...) -> int`.
`publish(event: dict) -> str` is the module's publisher seam (it wraps `agent-sub publish`); `error-intercept
journal` calls `main(publish)` and passes the remaining arguments through.

## Sources

Two `journalctl -o json --all` followers run side by side, each restarted with exponential backoff
(1, 2, 4 ... 60 s; a run longer than 30 s resets it):

* **user journal**: `journalctl --user -f` (gnome-shell, extensions, user units, `systemd --user`).
* **kernel ring**: `journalctl -k -f` (`segfault at ... in lib...[...]` lines; the user is in group `adm`, so
  no root is needed). `--no-kernel` skips it.

Both read `--since=now` on a fresh start, or `--after-cursor=<saved>` after a restart (see Cursor).
`--output-fields` trims each entry to the nine fields the rules use, and `--all` keeps long messages (without
it journalctl prints `"MESSAGE": null` for anything over 4 KB, which would hide long JS stacks).

Reading is safe by construction: lines over 1 MiB are skipped and counted, `MESSAGE` may be a string or a
byte array (binary/invalid UTF-8 is decoded with replacement and control bytes are dropped), `null`/missing
`MESSAGE` entries are counted and skipped, and a message is cut to 16 KiB before any regex sees it.

### Nested test shells and foreign shells

Agents test shell changes in nested `gnome-shell --headless ...` instances, and those crash a lot (20 kernel
`segfault at` lines for gnome-shell in one boot on the development machine, none of them the session shell). A
kernel line only carries a pid, and the process is gone by the time the line is written, so the source learns
pids from the journal:

* an entry from `/usr/bin/gnome-shell` (`_EXE`) whose `_CMDLINE` contains `--headless`, `--virtual-monitor` or `--nested` marks that pid **nested** (other executables, such as a headless browser, never enter the table);
* an entry from `/usr/bin/gnome-shell` (`_EXE`) in a `org.gnome.Shell@*` user unit marks the pid **session**;
* at start the source reads this boot's `gnome-shell` lines once (`journalctl --user -b -t gnome-shell`) to
  learn the session pid, and again, at most every 5 s, when a crash names a pid it has not seen (the session
  may have restarted and its lines not have been processed yet); it also checks `/proc/<pid>/cmdline` while
  the process is still alive.

A gnome-shell `segfault at` line from a **nested** pid is published at the rule's normal severity (`critical`) and tagged
`nested-test-shell` (context for the agent: real bug or test artefact); a pid that is neither (the session pid is known and
this is another pid) is `info` with tag `not-session-shell`. A journal message from a process whose command line has a nested
marker is likewise kept at its rule's severity and tagged. **The nested exemption is a switch, default OFF** (`nested_test_shell.exempt` in
`intercept-rules.json`, below). **Known limit:** the kernel prints the crashing
**thread's** name and id, not the process's. A crash on the main thread (`gnome-shell[pid]`, pid = process id)
is attributed as above. A crash on a worker thread is not attributable: if the worker kept the name
`gnome-shell` its id is a number the journal never showed, so a crash of the *session* shell on such a thread
is reported as `not-session-shell` (`info`); a worker with another name (`JS Helper`, `gmain`) inside
libmutter/libgjs/libmozjs is reported `critical` without the nested check. The apport source reports the real session crash with its full report either way. If the session shell
is not known (the seed read failed) the severity stays as the rule says and the event carries
`shell-pid-unverified`. `info` events go to existing subscribers and never spawn an agent (the library's spawn
threshold is `warning`).

### The nested-shell switch (shared with the apport path)

`data/intercept-rules.json` (user override `$XDG_CONFIG_HOME/error-intercept/intercept-rules.json`, merged field by
field, the user's value wins) holds `{"version": 1, "nested_test_shell": {"exempt": false, "mode": "drop", "note": "..."}}`.
**The module branch (error-intercept) owns and ships the file** and documents it in the module spec; this source only carries a
small local reader (`journal_rules.load_nested_exempt`), so a missing shipped file means the default, off. With `exempt` false
(default) nested-shell lines route like any other. With `exempt` true they are dropped: counted as `exempt_nested` in the
source's stats line, not published. Why it is an owner switch: hyperdock's nested-shell isolation helper (issue 44) already
keeps those crashes off the desktop; loop protection is the dedup, the rate limit, agent-sub's spawn caps and backoff, never the
exemption. A value that is not valid (bad JSON, wrong version, `exempt` not a boolean, unknown `mode`) means off and is logged
(`intercept rules: ...`). The file is re-read with the other rules every 30 s.

## Rules

`data/journal-rules.json` ships the defaults. A user file `$XDG_CONFIG_HOME/error-intercept/journal-rules.json`
overrides them **by id**: fields present replace the shipped ones (inside `match`, key by key), an unknown id
adds a rule, `"enabled": false` turns one off. A user file that does not parse, has the wrong `version`, has
a bad regex, or has the wrong shape anywhere (`"rules": 5`, `"match": null`, `"limits": "ab"`, a non-finite
window) is ignored as a whole with a log line (the shipped rules keep working); a broken edit while the
service runs keeps the previous rules. The service re-reads both files every 30 s when they change.
`--rules FILE` / `--user-rules FILE` override the two paths. A broken shipped file is a bug: exit code 2.

```json
{
  "version": 1,
  "limits": {"rate_per_min": 30, "burst": 30, "max_collapse_states": 512},
  "rules": [{
    "id": "shell-js-error", "enabled": true,
    "match": {"identifier": ["^gnome-shell$"], "message": ["^JS ERROR:"],
              "unit": [], "comm": [], "priority_max": 6},
    "kind": "js-error", "severity": "warning",
    "key_template": "{rule}|{msg}", "dedup_window_s": 300,
    "source_template": "gnome-shell", "text_template": "gnome-shell (pid {pid}) logged a JavaScript error:\n{message}"
  }],
  "ignore": [{"id": "own-services", "enabled": true, "reason": "...", "match": {"identifier": ["^error-intercept"]}}]
}
```

* `match` fields are **ANDed**; the regexes inside one field are **ORed** (`re.search`). `identifier` is
  `SYSLOG_IDENTIFIER`, `unit` is the user unit (else the system unit), `comm` is `_COMM`, `exe` is `_EXE`,
  `transport` is `_TRANSPORT`, `message` is the decoded `MESSAGE`, `priority_max` keeps syslog priorities `<=`
  N (0 is the worst). An empty `match` is rejected (it would match every line). Kernel entries have no
  `_COMM` or `_EXE`: a `comm` or `exe` filter never matches them.
* **Trust**: `SYSLOG_IDENTIFIER` and the message text are chosen by whoever writes the line (`logger -t kernel
  '...'` works for any local process), and `_COMM` is whatever the process set with `prctl`. `_EXE`,
  `_TRANSPORT`, `_CMDLINE` and the units come from journald and the kernel and cannot be changed by the
  sender. The shipped rules therefore match kernel lines by `transport: ^kernel$`, shell lines by
  `exe: ^/usr/(bin|libexec)/gnome-shell$` and systemd lines by its `_EXE`, never by identifier or comm
  alone; keep that in your own rules. Event text stays untrusted data for the agent even so (a process
  running as the same user can still run a binary at that path).
* Evaluation order: `ignore` entries first, then `rules` in file order; **the first match wins**, so put
  specific rules before general ones (`shell-extension-error` is above `shell-js-error`).
* Named groups of the first matching `message` regex become template variables (`(?P<unit>...)` gives
  `{unit}`). Built-ins: `{rule}` `{ident}` `{comm}` `{pid}` `{unit}` `{message}` (masked, truncated) `{first_line}`
  and `{msg}` (normalised first line). `{name|fallback}` renders `fallback` when the value is empty or the
  group did not take part in the match (`{lib|none}`); without a fallback an unknown name renders empty. There
  is no attribute access.
* `key_template` builds the event `key`. Keep pids, times and addresses out of it. `{msg}` is the first line
  with pids, `0x` addresses, uuids, hex runs, numbers and path segments that look like ids replaced, so the
  same error from two shell processes has one key and the library dedups it.
* `dedup_window_s` is the collapse window (see Limits); `0` turns collapsing off for the rule.
* `severity` is `info`, `warning` or `critical`; `kind` is free text (`js-error`, `segfault`, `unit-failed`...).

### Defaults and why

| id | on | severity | Matches |
|---|---|---|---|
| `shell-segfault` | yes | critical | kernel `segfault at` (transport `kernel`) of `gnome-shell`, or of any thread inside libmutter, libgjs, libmozjs, gjs; with or without ` in lib[...]` (a call through a NULL pointer has none) and with thread names that contain spaces. Key: `exe`, `lib+offset`: the offset inside the library is stable across ASLR, the pid, the `ip` and the fault address are not (a fault address in the key would let a crash-looping process use up the rate limit with distinct keys). The event text is built from the validated fields only, never from the raw kernel line. |
| `kernel-segfault` | yes | warning | every other `segfault at` kernel line (a WebKit helper, an app). |
| `shell-extension-error` | yes | warning | gnome-shell lines `Extension <uuid>: ...` or `failed to load/enable/initialize extension <uuid>`. |
| `shell-js-error` | yes | warning | any other gnome-shell `JS ERROR:` line. |
| `unit-failed` | **no** | warning | `systemd[...]: Failed to start <unit>`. Off because it fires every minute on the development machine today (a broken guard unit failed 1,690 times in one boot), so it would flood the agent with a known problem. Turn it on once the noisy units are fixed. |
| `gjs-critical` | **no** | warning | `Gjs-CRITICAL` / `Gjs-WARNING`. Off: warnings are frequent and mostly harmless. |
| `gtk-warning` | **no** | warning | `Gtk/Gdk/GLib/GLib-GObject/Adwaita` `-WARNING`/`-CRITICAL`. Off for the same reason. |

Default `ignore`: the source's own lines (`error-intercept*`, `agent-sub` identifiers and the
`error-intercept*.service` unit). Without it an error in publishing would be journalled, matched, and published
again: a feedback loop.

Enable a noisy rule: `{"version": 1, "rules": [{"id": "unit-failed", "enabled": true}]}`.

### Add a rule

1. Find the real line: `journalctl --user -b -o json --all | grep -m1 'the text' | python3 -m json.tool`.
2. Add `{"id": "my-rule", "match": {"identifier": ["^name$"], "message": ["regex"]}, "kind": "...",
   "severity": "warning", "key_template": "{rule}|{msg}"}` to the user file.
3. Try it without publishing anything (below). Add a test with the recorded line if it ships as a default.

## Limits

* **Size**: event `text` at most 2 KB (a `[truncated N chars]` marker is appended), `key` at most 256 characters,
  `data` is a small fixed object (`rule`, `identifier`, `comm`, `pid`, `priority`, `unit`, `ts`, `count`,
  `tags`).
* **Secrets**: `Authorization`/`Proxy-Authorization` values (to the end of the line, any scheme),
  `Bearer`/`ghp_`/`github_pat_`/`sk-`/`xox`/`AKIA`/`AIza`/JWT shapes, `*token`, `*secret`, `*password`,
  `*api_key`, `*private_key` values (plain, quoted, or as JSON/dict keys such as `{"password": "..."}`) and
  `user:password@` URL credentials are replaced with `[masked]` in `text` and in the key; `/home/<user>`
  becomes `~`. Masking is a last line of defence, not a promise: the text is still data from the journal.
* **Repeats**: the first occurrence of a (severity, key) is published at once (a crash must not wait for a
  window). Equal ones inside `dedup_window_s` are counted and then reported as **one** summary event with
  `data.count` (total occurrences), `data.repeats`, `data.window_s` and `data.summary = true`; the summary goes
  out when the window closes (after the event that closed it, so it never takes that event's token), or at
  shutdown. A storm of 50 identical JS errors is two publishes. Windows are per severity, key and tags: a nested test shell's
  repeats never fold into a real crash's window (nor the reverse), so the real crash is
  published at once and its summary is not tagged as a test shell.
* **Rate**: a token bucket in the source (default 30 events/min, burst 30; `limits` in the rules file or
  `--rate-per-min`, which wins over the file; edits of `limits` apply on the next reload). Five tokens are kept
  back for `critical` events, so a flood of warnings cannot rate-limit a crash. Events over the limit are
  dropped and counted, and do not open a collapse window (a later repeat is published, not folded into an event
  that never left); once a token above the reserve is free the source publishes one `kind=rate-limit`,
  severity `info`, event with the dropped count, so a flood is never silent.
* **Publish failures**: `publish` may raise; the event waits in a bounded in-memory backlog (100) and is retried
  after 2, 4, 8 ... 300 s, at most 10 tries, 5 per tick (20 at shutdown) so a recovered `agent-sub` is not hit by
  the whole backlog at once. The loop never crashes on it. The backlog is lost if the process is killed
  (`agent-sub` itself persists events it has accepted).
* **Cursor**: `$XDG_STATE_HOME/error-intercept/journal.cursor` holds one journal cursor per stream. It is
  written atomically right after a publish and at most once a second otherwise, and on shutdown, so a restart
  resumes after the last handled entry and replays nothing twice. A follower that exits with a positive status
  and no output **twice in a row** while using a saved cursor drops it (rotated away, other boot) and continues
  from now; one failure, or a kill (OOM, signal), never costs the cursor. Access is under one lock (readers and
  the consumer both touch it); a failed write (disk full) is counted and retried, never fatal. A cursor file of
  the wrong shape is ignored.
* **Stop switch**: while `$XDG_STATE_HOME/error-intercept/DISABLED` exists nothing is published (no summaries,
  no retries) and the source keeps following; events seen meanwhile are skipped, not queued.
* **Signals**: SIGTERM/SIGINT stop the followers, drain the queue, flush summaries and the cursor, exit 0.
* **Resources**: unit limits `MemoryMax=200M`, `CPUQuota=20%`. The unit sets no filesystem or privilege
  sandbox on purpose: `agent-sub publish` runs inside the service and can start an agent session through
  `systemd-run --user --scope`, and the session inherits the sandbox, nice level and umask of its parent.
  (`ProtectKernelModules=` is also refused by the user manager on this machine: exit 218.)

## Try it read-only

Nothing below publishes anything or writes state:

```
journalctl --user -b -o json --all | error-intercept journal --stdin --dry-run
journalctl -b -k -o json --all | error-intercept journal --stdin --dry-run
error-intercept journal --once --since '-2h' --dry-run
```

`--dry-run` prints the events that would be published as JSON lines on stdout and a counter line
(`seen matched ignored published collapsed rate_limited ...`) on stderr. `--stdin` and `--replay FILE` read
recorded JSON lines (replay uses the entries' own timestamps, so an old storm collapses as it would have live);
`--once --since TIME` reads the journal once with the same arguments journalctl takes and exits. None of the
read modes touch the cursor file.

Exit codes: 0 clean stop, 2 bad arguments or unusable shipped rules.

## Not covered

Kernel OOM kills and panics, errors that only reach a terminal (a nested shell's stderr), crashes of processes
other users own, and anything a rule does not match. Window-based errors and crash reports have their own
sources; this one is the catch-all for what only the journal knows.
