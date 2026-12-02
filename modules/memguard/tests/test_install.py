"""install.sh / status.sh against a fake root (MEMGUARD_ROOT) with stubbed system commands.

Both scripts prefix every absolute path with MEMGUARD_ROOT and run each external command
(systemctl, groupadd, usermod, getent, docker, sysctl, runuser, findmnt, rm --version) through
MEMGUARD_<CMD> when set, so the tests exercise the real scripts as the test user. The stubs
keep their world in a state dir (unit active/enabled markers, the group file, docker's
answers) and append every call to a log the tests read back.

Run: python3 -B -m unittest discover -s modules/memguard/tests
"""

import hashlib
import json
import os
import pwd
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest

MODULE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.path.dirname(os.path.dirname(MODULE))
INSTALL = os.path.join(MODULE, "install.sh")
STATUS = os.path.join(MODULE, "status.sh")
LEGACY_HEADER = "#!/usr/bin/env bash\n# drain stale swap (installed by mem-guard.sh)\nset -eu\n"

# shipped file -> target, the module's table (spec § Module layout); read back from files.sh
SYSTEMCTL = textwrap.dedent("""\
    #!/bin/bash
    # systemctl stub: markers in $STUB_STATE (active.<unit>, enabled.<scope><unit>), every call logged.
    echo "systemctl $*" >>"$STUB_LOG"
    scope=""; cmd=""; units=(); now=0; prop=""
    while [ $# -gt 0 ]; do
      case "$1" in
        --global) scope="global."; shift ;;
        --user) scope="user."; shift ;;
        -M) shift 2 ;;
        --now) now=1; shift ;;
        -p) prop=$2; shift 2 ;;
        --value|--no-block|--quiet|--no-ask-password) shift ;;
        *) if [ -z "$cmd" ]; then cmd=$1; else units+=("${1%.service}"); fi; shift ;;
      esac
    done
    S=$STUB_STATE
    rc=0
    case "$cmd" in
      is-active)
        for u in "${units[@]}"; do
          if [ -e "$S/active.$u" ]; then echo active; else echo inactive; rc=3; fi
        done ;;
      is-enabled)
        for u in "${units[@]}"; do
          if [ -e "$S/enabled.$scope$u" ]; then echo enabled; else echo disabled; rc=1; fi
        done ;;
      enable)
        for u in "${units[@]}"; do
          touch "$S/enabled.$scope$u"
          [ "$now" = 1 ] && [ ! -e "$S/fail.$u" ] && touch "$S/active.$u"
        done ;;
      disable)
        for u in "${units[@]}"; do rm -f "$S/enabled.$scope$u"; [ "$now" = 1 ] && rm -f "$S/active.$u"; done ;;
      start|restart)
        for u in "${units[@]}"; do [ -e "$S/fail.$u" ] || touch "$S/active.$u"; done ;;
      stop)
        for u in "${units[@]}"; do rm -f "$S/active.$u"; done ;;
      show)
        for u in "${units[@]}"; do
          if [ -e "$S/active.$u" ]; then v=active; else v=inactive; fi
          if [ -e "$S/loaded.$u" ]; then l=loaded; else l=not-found; fi
          case "$prop" in ActiveState) echo "$v" ;; LoadState) echo "$l" ;; *) echo "$prop=" ;; esac
        done ;;
      daemon-reload|daemon-reexec|list-timers) ;;
      *) echo "systemctl stub: unknown verb $cmd" >&2; rc=2 ;;
    esac
    exit $rc
    """)

GETENT = textwrap.dedent("""\
    #!/bin/bash
    echo "getent $*" >>"$STUB_LOG"
    case "$1" in
      group) [ "$2" = memguard ] && [ -e "$STUB_STATE/group.memguard" ] && { cat "$STUB_STATE/group.memguard"; exit 0; }; exit 2 ;;
      passwd) echo "$2:x:1000:1000::/home/$2:/bin/bash"; exit 0 ;;
    esac
    exit 2
    """)

GROUPADD = textwrap.dedent("""\
    #!/bin/bash
    echo "groupadd $*" >>"$STUB_LOG"
    echo "memguard:x:990:" >"$STUB_STATE/group.memguard"
    """)

USERMOD = textwrap.dedent("""\
    #!/bin/bash
    echo "usermod $*" >>"$STUB_LOG"
    # usermod -aG memguard USER
    f=$STUB_STATE/group.memguard
    [ -e "$f" ] || { echo "group memguard missing" >&2; exit 6; }
    line=$(cat "$f")
    members=${line##*:}
    if [ -z "$members" ]; then line="$line$3"; else line="$line,$3"; fi
    echo "$line" >"$f"
    """)

SYSCTL = textwrap.dedent("""\
    #!/bin/bash
    echo "sysctl $*" >>"$STUB_LOG"
    case "$1" in
      --system) exit 0 ;;
      -n) f=$STUB_STATE/sysctl.$2; if [ -e "$f" ]; then cat "$f"; else echo 0; fi ;;
    esac
    """)

RUNUSER = textwrap.dedent("""\
    #!/bin/bash
    # runuser -u USER -- CMD...: `memguard status` answers from $STUB_STATE/cli-ok; the rest only logs.
    echo "runuser $*" >>"$STUB_LOG"
    while [ "$1" != -- ]; do shift; done; shift
    case "$1 $2" in
      */memguard\\ status) [ -e "$STUB_STATE/cli-ok" ] && exit 0; echo "memguard: daemon unreachable" >&2; exit 1 ;;
    esac
    exit 0
    """)

DOCKER = textwrap.dedent("""\
    #!/bin/bash
    echo "docker $*" >>"$STUB_LOG"
    [ -e "$STUB_STATE/docker.installed" ] || { echo "docker: command not found" >&2; exit 127; }
    case "$1" in
      ps) [ -e "$STUB_STATE/docker.ps" ] && cat "$STUB_STATE/docker.ps"; exit 0 ;;
      inspect) [ -e "$STUB_STATE/docker.parents" ] && cat "$STUB_STATE/docker.parents"; exit 0 ;;
    esac
    exit 0
    """)

RM_GNU = "#!/bin/bash\necho 'rm (GNU coreutils) 9.5'\n"
RM_UUTILS = "#!/bin/bash\necho 'rm 0.8.0'\n"
DPKG = '#!/bin/bash\necho "dpkg $*" >>"$STUB_LOG"\n[ -e "$STUB_STATE/missing.$2" ] && exit 1\nexit 0\n'
# findmnt -bno FSTYPE,USED --target /tmp: $STUB_STATE/tmp.mount holds "<fstype> <bytes>" (default: on disk)
FINDMNT = textwrap.dedent("""\
    #!/bin/bash
    echo "findmnt $*" >>"$STUB_LOG"
    if [ -e "$STUB_STATE/tmp.mount" ]; then cat "$STUB_STATE/tmp.mount"; else echo "ext4 123456789"; fi
    """)


def shipped_files():
    """The table of files.sh as (src, dst, mode) tuples, read from the script itself."""
    out = subprocess.run(
        ["bash", "-c", f'source "{MODULE}/files.sh"; printf "%s\\n" "${{files[@]}}"'],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [tuple(line.split(":")) for line in out.splitlines() if line]


class FakeRoot:
    def __init__(self, tmp):
        self.root = os.path.join(tmp, "root")
        self.state = os.path.join(tmp, "state")
        self.stubs = os.path.join(tmp, "stubs")
        self.log = os.path.join(tmp, "calls.log")
        for d in (self.root, self.state, self.stubs):
            os.makedirs(d)
        self.user = pwd.getpwuid(os.getuid()).pw_name
        self.home = self.path(f"/home/{self.user}")
        os.makedirs(os.path.join(self.home, ".config", "ubuntu-tweaks"))
        os.makedirs(self.path("/tmp"))
        self.write("/run/memguard/sock", "")  # the daemon's socket, as if it were serving
        for name, body in (
            ("systemctl", SYSTEMCTL),
            ("getent", GETENT),
            ("groupadd", GROUPADD),
            ("usermod", USERMOD),
            ("sysctl", SYSCTL),
            ("runuser", RUNUSER),
            ("docker", DOCKER),
            ("rm", RM_GNU),
            ("dpkg", DPKG),
            ("findmnt", FINDMNT),
        ):
            self.stub(name, body)

    def stub(self, name, body):
        p = os.path.join(self.stubs, name)
        with open(p, "w") as f:
            f.write(body)
        os.chmod(p, 0o755)
        return p

    def path(self, absolute):
        return self.root + absolute

    def write(self, absolute, text, mode=None):
        p = self.path(absolute)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)
        if mode is not None:
            os.chmod(p, mode)
        return p

    def read(self, absolute):
        with open(self.path(absolute)) as f:
            return f.read()

    def mark(self, name, text=""):
        with open(os.path.join(self.state, name), "w") as f:
            f.write(text)

    def unmark(self, name):
        try:
            os.unlink(os.path.join(self.state, name))
        except FileNotFoundError:
            pass

    def env(self, **extra):
        env = dict(os.environ)
        env.pop("JOURNAL_STREAM", None)
        env.update(
            MEMGUARD_ROOT=self.root,
            MEMGUARD_SYSTEMCTL=os.path.join(self.stubs, "systemctl"),
            MEMGUARD_GETENT=os.path.join(self.stubs, "getent"),
            MEMGUARD_GROUPADD=os.path.join(self.stubs, "groupadd"),
            MEMGUARD_USERMOD=os.path.join(self.stubs, "usermod"),
            MEMGUARD_SYSCTL=os.path.join(self.stubs, "sysctl"),
            MEMGUARD_RUNUSER=os.path.join(self.stubs, "runuser"),
            MEMGUARD_DOCKER=os.path.join(self.stubs, "docker"),
            MEMGUARD_RM=os.path.join(self.stubs, "rm"),
            MEMGUARD_DPKG=os.path.join(self.stubs, "dpkg"),
            MEMGUARD_FINDMNT=os.path.join(self.stubs, "findmnt"),
            MEMGUARD_HEALTH_TIMEOUT_S="1",
            SUDO_USER=self.user,
            STUB_STATE=self.state,
            STUB_LOG=self.log,
        )
        env.update(extra)
        return env

    def run(self, script, *args, **extra):
        return subprocess.run([script, *args], env=self.env(**extra), capture_output=True, text=True, timeout=180)

    def install(self, *args, **extra):
        return self.run(INSTALL, *args, **extra)

    def status(self, *args, **extra):
        return self.run(STATUS, *args, **extra)

    def calls(self):
        try:
            with open(self.log) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def clear_calls(self):
        try:
            os.unlink(self.log)
        except FileNotFoundError:
            pass


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="memguard-install-")
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeRoot(self.tmp.name)

    def installed(self):
        r = self.fake.install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def user_class(self, name="agents"):
        """A class in the owner's ~/.config/memguard/policy.d (the migration gate's proxy for
        'agent sessions are covered')."""
        user_policy = os.path.join(self.fake.home, ".config", "memguard", "policy.d")
        os.makedirs(user_policy, exist_ok=True)
        with open(os.path.join(user_policy, "50-agents.toml"), "w") as f:
            f.write(f'[[class]]\nname = "{name}"\nmatch = {{ cgroup = "user.slice/*/*/omp.slice/omp-*.scope" }}\n')


class Installer(Case):
    def test_dry_run_exits_3_when_pending_and_0_when_installed(self):
        r = self.fake.install("--dry-run")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("+ /usr/local/sbin/memguard", r.stdout)
        self.assertIn("+ /etc/systemd/system/memguard.service", r.stdout)
        self.assertIn("dry run, nothing changed", r.stdout)
        self.assertFalse(os.path.exists(self.fake.path("/usr/local/sbin/memguard")))
        for call in self.fake.calls():
            self.assertTrue(
                call.startswith(("systemctl is-", "systemctl --global is-", "getent", "dpkg -s", "findmnt")), call
            )
        self.installed()
        r = self.fake.install("--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("nothing to change", r.stdout)

    def test_second_run_reports_nothing_to_change(self):
        first = self.installed()
        self.assertIn("installed /usr/local/sbin/memguard", first.stdout)
        self.fake.clear_calls()
        second = self.installed()
        self.assertIn("memguard: nothing to change", second.stdout)
        self.assertNotIn("installed /", second.stdout)
        for line in self.fake.calls():
            self.assertFalse(line.startswith(("systemctl restart", "systemctl daemon-reload", "sysctl --system")), line)

    def test_every_table_entry_installed_with_mode(self):
        self.installed()
        files = shipped_files()
        self.assertGreater(len(files), 25)
        for src, dst, mode in files:
            p = self.fake.path(dst)
            self.assertTrue(os.path.isfile(p), dst)
            self.assertEqual(oct(stat.S_IMODE(os.stat(p).st_mode)), oct(int(mode, 8)), dst)
        libs = sorted(os.listdir(self.fake.path("/usr/local/lib/memguard")))
        self.assertEqual(
            libs,
            [
                "memguard_actions.py",
                "memguard_config.py",
                "memguard_engine.py",
                "memguard_policy.py",
                "memguard_proto.py",
                "memguard_sample.py",
                "memguard_swap.py",
            ],
        )
        # the installed daemon finds its libs through its own sys.path line, not the cwd
        r = subprocess.run(
            [sys.executable, "-B", self.fake.path("/usr/local/sbin/memguard"), "--help"],
            capture_output=True,
            text=True,
            cwd="/",
            env={"PATH": os.environ["PATH"], "PYTHONPATH": self.fake.path("/usr/local/lib/memguard")},
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.isfile(self.fake.path("/usr/local/libexec/memguard/dialog")))
        self.assertTrue(os.path.isfile(self.fake.path("/usr/local/libexec/memguard/docker-name")))
        self.assertTrue(os.path.isfile(self.fake.path("/etc/systemd/user/memguard-dialog.service")))
        self.assertTrue(os.path.isfile(self.fake.path("/etc/sysctl.d/93-memguard-reclaim.conf")))
        self.assertTrue(os.path.isfile(self.fake.path("/etc/logrotate.d/memguard")))
        self.assertTrue(os.path.isfile(self.fake.path("/etc/default/earlyoom")))
        self.assertTrue(os.path.isfile(self.fake.path("/etc/systemd/system/docker-limited.slice")))
        self.assertTrue(os.path.isfile(self.fake.path("/etc/systemd/system/-.slice.d/90-memguard.conf")))
        self.assertTrue(os.path.isfile(self.fake.path("/etc/systemd/oomd.conf.d/90-memguard.conf")))
        for name in ("00-protected.toml", "10-desktop.toml", "20-docker.toml"):
            self.assertTrue(os.path.isfile(self.fake.path(f"/etc/memguard/policy.d/{name}")), name)

    def test_libexec_dir_is_0755_and_group_and_user_dir_created(self):
        self.installed()
        libexec = self.fake.path("/usr/local/libexec/memguard")
        self.assertEqual(stat.S_IMODE(os.stat(libexec).st_mode), 0o755)
        calls = self.fake.calls()
        self.assertIn("groupadd --system memguard", calls)
        self.assertIn(f"usermod -aG memguard {self.fake.user}", calls)
        user_policy = os.path.join(self.fake.home, ".config", "memguard", "policy.d")
        self.assertTrue(os.path.isdir(user_policy))
        self.assertEqual(os.stat(user_policy).st_uid, os.getuid())
        self.assertTrue(os.path.isdir(self.fake.path("/var/log/memguard")))
        self.fake.clear_calls()
        self.installed()
        self.assertNotIn("groupadd --system memguard", self.fake.calls())
        self.assertNotIn(f"usermod -aG memguard {self.fake.user}", self.fake.calls())

    def test_memguard_service_rendered_for_the_user(self):
        self.installed()
        unit = self.fake.read("/etc/systemd/system/memguard.service")
        self.assertIn(
            "ExecStart=/usr/bin/python3 -u /usr/local/sbin/memguard --policy-dir /etc/memguard/policy.d "
            f"--policy-dir /home/{self.fake.user}/.config/memguard/policy.d\n",
            unit,
        )
        for line in (
            "Type=notify",
            "NotifyAccess=main",
            "WatchdogSec=30",
            "Nice=-10",
            "OOMScoreAdjust=-900",
            "MemoryMin=256M",
            "LimitMEMLOCK=infinity",
            "CPUWeight=500",
            "IOWeight=500",
            "Restart=always",
            "RestartSec=5",
            "RuntimeDirectory=memguard",
            "RuntimeDirectoryMode=0750",
            "RuntimeDirectoryPreserve=yes",
            "ExecStartPre=/usr/bin/chgrp memguard /run/memguard",
            "Environment=PYTHONUNBUFFERED=1",
            "StandardOutput=null",
            "StandardError=journal",
            "WantedBy=multi-user.target",
        ):
            self.assertIn(f"\n{line}\n", unit, line)
        self.assertNotIn("After=multi-user.target", unit)
        self.assertNotIn("@USER@", unit)
        self.assertTrue(unit.startswith("# installed by ubuntu-tweaks/memguard"))

    def test_units_enabled_and_restarted_on_change(self):
        self.installed()
        calls = self.fake.calls()
        self.assertIn("systemctl enable --now swap-drain.timer", calls)
        self.assertIn("systemctl enable --now tmp-reaper.timer", calls)
        self.assertIn("systemctl enable --now memguard.service", calls)
        self.assertIn("systemctl --global enable memguard-dialog.service", calls)
        self.assertIn(f"systemctl --user -M {self.fake.user}@ start memguard-dialog.service", calls)
        self.assertIn("systemctl daemon-reload", calls)
        self.assertIn("systemctl restart systemd-oomd", calls)
        self.assertIn("systemctl restart earlyoom", calls)
        self.assertIn("sysctl --system", calls)
        self.assertTrue(any(c.startswith("systemctl restart") and "docker" in c for c in calls) is False)
        # a rewritten timer keeps its old schedule until restarted
        self.fake.write(
            "/etc/systemd/system/swap-drain.timer",
            "# installed by ubuntu-tweaks/memguard\n[Timer]\nOnUnitActiveSec=1h\n",
        )
        self.fake.clear_calls()
        self.installed()
        calls = self.fake.calls()
        self.assertIn("systemctl restart swap-drain.timer", calls)
        self.assertNotIn("systemctl restart memguard.service", calls)
        self.assertNotIn("systemctl restart earlyoom", calls)
        # a changed lib restarts the daemon
        self.fake.write("/usr/local/lib/memguard/memguard_engine.py", "# stale\n", 0o644)
        self.fake.clear_calls()
        self.installed()
        self.assertIn("systemctl restart memguard.service", self.fake.calls())
        # active but disabled with changed code: enable --now alone would keep the old process
        self.fake.unmark("enabled.memguard")
        self.fake.write("/usr/local/lib/memguard/memguard_engine.py", "# stale again\n", 0o644)
        self.fake.clear_calls()
        self.installed()
        calls = self.fake.calls()
        self.assertIn("systemctl enable --now memguard.service", calls)
        self.assertIn("systemctl restart memguard.service", calls)

    def test_missing_apt_dependency_stops_before_any_change(self):
        self.fake.mark("missing.earlyoom")
        r = self.fake.install()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("sudo apt install earlyoom", r.stderr)
        self.assertFalse(os.path.exists(self.fake.path("/usr/local/sbin/memguard")))

    def test_new_group_membership_is_announced_once(self):
        r = self.installed()
        self.assertIn(f"! {self.fake.user} joined group memguard", r.stdout)
        r = self.installed()
        self.assertNotIn("joined group memguard", r.stdout)

    def test_renames_old_files_once(self):
        self.fake.write("/etc/sysctl.d/92-mem-guard.conf", "vm.swappiness = 10\n")
        self.fake.write("/etc/systemd/system/-.slice.d/90-oomd-swap.conf", "[Slice]\nManagedOOMSwap=kill\n")
        self.fake.write("/etc/systemd/oomd.conf.d/90-mem-guard.conf", "[OOM]\nSwapUsedLimit=80%\n")
        self.fake.write("/var/log/hang-probe/sentinel.log", "old log\n")
        r = self.fake.install("--dry-run")
        self.assertEqual(r.returncode, 3)
        self.assertIn("> /etc/sysctl.d/92-mem-guard.conf -> /etc/sysctl.d/92-memguard.conf", r.stdout)
        self.assertTrue(os.path.exists(self.fake.path("/etc/sysctl.d/92-mem-guard.conf")), "dry run moves nothing")
        r = self.installed()
        self.assertIn("> /etc/sysctl.d/92-mem-guard.conf -> /etc/sysctl.d/92-memguard.conf", r.stdout)
        for old in (
            "/etc/sysctl.d/92-mem-guard.conf",
            "/etc/systemd/system/-.slice.d/90-oomd-swap.conf",
            "/etc/systemd/oomd.conf.d/90-mem-guard.conf",
            "/var/log/hang-probe/sentinel.log",
        ):
            self.assertFalse(os.path.exists(self.fake.path(old)), old)
        self.assertEqual(self.fake.read("/var/log/memguard/sentinel.log"), "old log\n")
        # the renamed files were then brought to the shipped content (the old content is shown as ~)
        self.assertIn("~ /etc/sysctl.d/92-memguard.conf", r.stdout)
        self.assertIn("vm.swappiness = 10", self.fake.read("/etc/sysctl.d/92-memguard.conf"))
        self.assertIn("ManagedOOMSwap=kill", self.fake.read("/etc/systemd/system/-.slice.d/90-memguard.conf"))
        second = self.installed()
        self.assertIn("nothing to change", second.stdout)
        self.assertNotIn("> /", second.stdout)

    def test_swap_kill_is_off_while_tmp_is_a_large_tmpfs(self):
        """2026-10-17: a tmpfs /tmp holding 19 GB filled swap with file pages and the swap-kill
        hit an agent scope with 14 GB free. With > 2 GB on a tmpfs /tmp the -.slice drop-in is
        rendered ManagedOOMSwap=auto (the reason printed); on disk, or a small tmpfs, kill."""
        dropin = "/etc/systemd/system/-.slice.d/90-memguard.conf"
        self.fake.mark("tmp.mount", f"tmpfs {19 * 1024**3}\n")
        r = self.fake.install("--dry-run")
        self.assertIn(
            "oomd swap-kill (-.slice ManagedOOMSwap=auto): /tmp is a tmpfs holding 19 GB (> 2 GB): oomd swap-kill off (auto)",
            r.stdout,
        )
        r = self.installed()
        self.assertIn("ManagedOOMSwap=auto", self.fake.read(dropin))
        self.assertNotIn("ManagedOOMSwap=kill", self.fake.read(dropin))
        self.assertNotIn("@SWAP_MODE@", self.fake.read(dropin))
        self.assertIn("oomd swap-kill: ManagedOOMSwap=auto", r.stdout)
        status = self.fake.status()
        self.assertEqual(status.returncode, 0, status.stdout)
        self.assertIn("oomd swap-kill: ManagedOOMSwap=auto (/tmp is a tmpfs holding 19 GB", status.stdout)
        # the reboot moved /tmp to disk: the installed `auto` is drift, the installer flips it to kill
        self.fake.mark("tmp.mount", "ext4 55555555555\n")
        status = self.fake.status()
        self.assertEqual(status.returncode, 3, status.stdout)
        self.assertIn(f"~ {dropin}", status.stdout)
        self.fake.clear_calls()
        r = self.installed()
        self.assertIn("oomd swap-kill (-.slice ManagedOOMSwap=kill): /tmp is on disk (ext4)", r.stdout)
        self.assertIn("ManagedOOMSwap=kill", self.fake.read(dropin))
        self.assertIn("systemctl restart systemd-oomd", self.fake.calls())
        self.assertEqual(self.fake.status().returncode, 0)

    def test_swap_kill_stays_on_for_a_small_tmpfs(self):
        self.fake.mark("tmp.mount", f"tmpfs {1024**3}\n")
        r = self.installed()
        self.assertIn(
            "oomd swap-kill (-.slice ManagedOOMSwap=kill): /tmp is a tmpfs holding 1024 MB (≤ 2 GB)", r.stdout
        )
        self.assertIn("ManagedOOMSwap=kill", self.fake.read("/etc/systemd/system/-.slice.d/90-memguard.conf"))

    def test_mem_sentinel_removed_only_after_memguard_healthy(self):
        self.user_class()
        self.fake.write("/etc/systemd/system/mem-sentinel.service", "[Unit]\nDescription=mem-sentinel\n")
        self.fake.write("/usr/local/sbin/mem-sentinel", "#!/usr/bin/env python3\n", 0o755)
        self.fake.mark("fail.memguard")  # the unit does not come up
        r = self.fake.install("--dry-run")
        self.assertEqual(r.returncode, 3)
        self.assertIn("* mem-sentinel.service: disable and remove once memguard is healthy", r.stdout)
        r = self.fake.install()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("memguard not healthy; mem-sentinel kept", r.stdout)
        self.assertTrue(os.path.exists(self.fake.path("/etc/systemd/system/mem-sentinel.service")))
        self.assertTrue(os.path.exists(self.fake.path("/usr/local/sbin/mem-sentinel")))
        self.assertNotIn("systemctl disable --now mem-sentinel.service", self.fake.calls())
        # active, but the socket is missing or the CLI cannot reach the daemon: still kept
        self.fake.unmark("fail.memguard")
        os.unlink(self.fake.path("/run/memguard/sock"))
        r = self.fake.install()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("memguard not healthy; mem-sentinel kept", r.stdout)
        self.fake.write("/run/memguard/sock", "")
        r = self.fake.install()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn("systemctl disable --now mem-sentinel.service", self.fake.calls())
        # healthy: active + socket + `memguard status` exit 0
        self.fake.mark("cli-ok")
        self.fake.clear_calls()
        r = self.installed()
        self.assertIn("- /etc/systemd/system/mem-sentinel.service (mem-sentinel)", r.stdout)
        self.assertIn("- /usr/local/sbin/mem-sentinel (mem-sentinel)", r.stdout)
        calls = self.fake.calls()
        self.assertIn("systemctl disable --now mem-sentinel.service", calls)
        self.assertIn(f"runuser -u {self.fake.user} -- {self.fake.path('/usr/local/bin/memguard')} status", calls)
        self.assertGreater(
            calls.index("systemctl daemon-reload", calls.index("systemctl disable --now mem-sentinel.service")), 0
        )
        self.assertFalse(os.path.exists(self.fake.path("/etc/systemd/system/mem-sentinel.service")))
        self.assertFalse(os.path.exists(self.fake.path("/usr/local/sbin/mem-sentinel")))
        self.assertIn("nothing to change", self.installed().stdout)

    def test_mem_sentinel_kept_until_a_user_policy_class_exists(self):
        """P1-2: healthy daemon, but nothing in ~/.config/memguard/policy.d covers the agent
        sessions yet: mem-sentinel stays (installed, migration pending — exit 0, status
        reports it as information, not drift) until a user class appears."""
        self.fake.write("/etc/systemd/system/mem-sentinel.service", "[Unit]\nDescription=mem-sentinel\n")
        self.fake.write("/usr/local/sbin/mem-sentinel", "#!/usr/bin/env python3\n", 0o755)
        self.fake.mark("cli-ok")
        r = self.fake.install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(
            "mem-sentinel kept: no user policy class yet (install the agent policy, then run install.sh again)",
            r.stdout,
        )
        self.assertTrue(os.path.exists(self.fake.path("/usr/local/sbin/mem-sentinel")))
        self.assertNotIn("systemctl disable --now mem-sentinel.service", self.fake.calls())
        r = self.fake.status()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("mem-sentinel: kept (no user policy)", r.stdout)
        self.assertNotIn("~ mem-sentinel", r.stdout)
        # an [oomd]-only user file is not a class either
        user_policy = os.path.join(self.fake.home, ".config", "memguard", "policy.d")
        with open(os.path.join(user_policy, "50-agents.toml"), "w") as f:
            f.write("[oomd]\npressure_kill = []\n")
        r = self.fake.install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("mem-sentinel kept: no user policy class yet", r.stdout)
        # one class: removed
        self.user_class()
        self.fake.clear_calls()
        r = self.installed()
        self.assertIn("- /usr/local/sbin/mem-sentinel (mem-sentinel)", r.stdout)
        self.assertIn("systemctl disable --now mem-sentinel.service", self.fake.calls())
        self.assertFalse(os.path.exists(self.fake.path("/usr/local/sbin/mem-sentinel")))
        self.assertEqual(self.fake.status().returncode, 0)

    def test_daemon_json_merge_keeps_other_keys(self):
        original = (
            json.dumps({"runtimes": {"nvidia": {"args": [], "path": "nvidia-container-runtime"}}}, indent=4) + "\n"
        )
        self.fake.write("/etc/docker/daemon.json", original, 0o600)
        r = self.fake.install("--dry-run")
        self.assertIn('* /etc/docker/daemon.json: merge "cgroup-parent": "docker-limited.slice"', r.stdout)
        self.installed()
        data = json.loads(self.fake.read("/etc/docker/daemon.json"))
        self.assertEqual(data["cgroup-parent"], "docker-limited.slice")
        self.assertEqual(data["runtimes"]["nvidia"]["path"], "nvidia-container-runtime")
        self.assertFalse(any("docker" in c and "restart" in c for c in self.fake.calls()), "docker is never restarted")
        # written atomically next to a backup of the previous file, the file's own mode kept
        self.assertEqual(self.fake.read("/etc/docker/daemon.json.memguard-bak"), original)
        self.assertEqual(stat.S_IMODE(os.stat(self.fake.path("/etc/docker/daemon.json")).st_mode), 0o600)
        self.assertEqual(sorted(os.listdir(self.fake.path("/etc/docker"))), ["daemon.json", "daemon.json.memguard-bak"])
        second = self.installed()
        self.assertIn("nothing to change", second.stdout)
        self.assertEqual(json.loads(self.fake.read("/etc/docker/daemon.json")), data)

    def test_unreadable_daemon_json_is_not_drift(self):
        p = self.fake.write("/etc/docker/daemon.json", "{}\n")
        self.installed()
        os.chmod(p, 0)
        self.addCleanup(os.chmod, p, 0o644)
        r = self.fake.install("--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("? /etc/docker/daemon.json: not readable without sudo (compared on the real run)", r.stdout)
        self.assertIn("nothing to change", r.stdout)
        r = self.fake.status()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("? /etc/docker/daemon.json (not readable without sudo", r.stdout)
        self.assertNotIn("no cgroup-parent", r.stdout)

    def test_unsearchable_parent_dir_is_vouched_for_by_the_stamp(self):
        """Rootless: /etc/polkit-1/rules.d is root:polkitd 0750, so the rule file is invisible. The
        install stamp (written by the root install) vouches for the rendering; it is not a missing
        file to install, and without the stamp it is unverified, hence drift."""
        self.installed()
        rules_d = self.fake.path("/etc/polkit-1/rules.d")
        rule = "/etc/polkit-1/rules.d/50-memguard-swap-drain.rules"
        os.chmod(rules_d, 0)
        self.addCleanup(os.chmod, rules_d, 0o755)
        r = self.fake.install("--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("+ " + rule, r.stdout)
        self.assertIn("nothing to change", r.stdout)
        r = self.fake.status()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        os.remove(self.fake.path("/etc/memguard/installed.sha256"))
        r = self.fake.install("--dry-run")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn(f"? {rule}: not readable without sudo and the install stamp does not vouch for it", r.stdout)
        r = self.fake.status()
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn(f"? {rule} (not readable without sudo and the install stamp does not vouch for it)", r.stdout)
        # a search-only parent (0711) still lets the file be compared: drift is not masked
        os.chmod(rules_d, 0o755)
        self.fake.write(rule, "// drifted\n")
        os.chmod(rules_d, 0o711)
        r = self.fake.status()
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn(f"~ {rule}", r.stdout)

    def test_no_docker_dir_means_no_daemon_json(self):
        self.installed()
        self.assertFalse(os.path.exists(self.fake.path("/etc/docker/daemon.json")))

    def test_malformed_daemon_json_is_refused_before_any_change(self):
        for text in ('{"runtimes": {},}\n', "[]\n", "null\n"):
            with self.subTest(text=text):
                self.fake.write("/etc/docker/daemon.json", text)
                r = self.fake.install()
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("/etc/docker/daemon.json cannot be merged into", r.stderr)
                self.assertFalse(os.path.exists(self.fake.path("/usr/local/sbin/memguard")), "nothing installed")
                self.assertEqual(self.fake.read("/etc/docker/daemon.json"), text, "left as it was")

    def test_stopped_kill_layer_is_started_again(self):
        self.installed()
        self.fake.unmark("active.earlyoom")
        r = self.fake.status()
        self.assertEqual(r.returncode, 3)
        self.assertIn("~ earlyoom.service inactive", r.stdout)
        self.fake.clear_calls()
        r = self.installed()
        self.assertIn("* earlyoom.service (inactive): systemctl start", r.stdout)
        self.assertIn("systemctl start earlyoom.service", self.fake.calls())
        self.assertNotIn("systemctl restart earlyoom", self.fake.calls())
        self.assertEqual(self.fake.status().returncode, 0)

    def test_installed_daemon_hands_cli_verbs_to_the_cli(self):
        """Ubuntu's PATH has /usr/local/sbin before /usr/local/bin: `memguard status` in a shell
        reaches the daemon binary, which execs the CLI for a leading verb."""
        self.installed()
        env = {"PATH": os.environ["PATH"], "PYTHONPATH": self.fake.path("/usr/local/lib/memguard")}
        r = subprocess.run(
            [sys.executable, "-B", self.fake.path("/usr/local/sbin/memguard"), "status", "-h"],
            capture_output=True,
            text=True,
            cwd="/",
            env=env,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("memguard daemon", r.stdout)
        self.assertIn("status", r.stdout)
        r = subprocess.run(
            [sys.executable, "-B", self.fake.path("/usr/local/sbin/memguard"), "--help"],
            capture_output=True,
            text=True,
            cwd="/",
            env=env,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("memguard daemon", r.stdout)

    def test_oomd_pressure_kill_dropins(self):
        user_policy = os.path.join(self.fake.home, ".config", "memguard", "policy.d")
        os.makedirs(user_policy)
        for s in ("omp.slice", "agents.slice"):
            self.fake.mark(f"loaded.{s}")  # the system manager knows these slices
        with open(os.path.join(user_policy, "50-agents.toml"), "w") as f:
            f.write('[oomd]\npressure_kill = ["omp.slice", "agents.slice"]\n')
        r = self.fake.install("--dry-run")
        self.assertIn("+ /etc/systemd/system/omp.slice.d/90-memguard.conf", r.stdout)
        self.installed()
        for slice_ in ("omp.slice", "agents.slice"):
            text = self.fake.read(f"/etc/systemd/system/{slice_}.d/90-memguard.conf")
            self.assertTrue(text.startswith("# installed by ubuntu-tweaks/memguard"), text)
            self.assertIn("[Slice]\nManagedOOMMemoryPressure=kill\n", text)
        self.assertIn("nothing to change", self.installed().stdout)
        self.assertEqual(self.fake.status().returncode, 0)
        # the root slice is refused: its drop-in is the shipped ManagedOOMSwap=kill
        with open(os.path.join(user_policy, "50-agents.toml"), "w") as f:
            f.write('[oomd]\npressure_kill = ["omp.slice", "agents.slice", "-.slice"]\n')
        r = self.installed()
        self.assertIn("pressure_kill lists -.slice: not rendered", r.stderr)
        self.assertIn("ManagedOOMSwap=kill", self.fake.read("/etc/systemd/system/-.slice.d/90-memguard.conf"))
        self.assertEqual(self.fake.status().returncode, 0)
        # a slice dropped from the policy loses its drop-in (else oomd keeps killing there)
        with open(os.path.join(user_policy, "50-agents.toml"), "w") as f:
            f.write('[oomd]\npressure_kill = ["omp.slice"]\n')
        r = self.fake.status()
        self.assertEqual(r.returncode, 3)
        self.assertIn(
            "~ /etc/systemd/system/agents.slice.d/90-memguard.conf (oomd drop-in, slice no longer in the policy)",
            r.stdout,
        )
        self.fake.clear_calls()
        r = self.installed()
        self.assertIn(
            "- /etc/systemd/system/agents.slice.d/90-memguard.conf (oomd drop-in, slice no longer in the policy)",
            r.stdout,
        )
        self.assertFalse(os.path.exists(self.fake.path("/etc/systemd/system/agents.slice.d/90-memguard.conf")))
        self.assertTrue(os.path.exists(self.fake.path("/etc/systemd/system/omp.slice.d/90-memguard.conf")))
        self.assertTrue(
            os.path.exists(self.fake.path("/etc/systemd/system/-.slice.d/90-memguard.conf")), "the shipped one stays"
        )
        self.assertIn("systemctl restart systemd-oomd", self.fake.calls())
        self.assertEqual(self.fake.status().returncode, 0)
        # a foreign drop-in (no module header) is never touched
        self.fake.write(
            "/etc/systemd/system/other.slice.d/90-memguard.conf", "[Slice]\nManagedOOMMemoryPressure=kill\n"
        )
        self.assertIn("nothing to change", self.installed().stdout)
        self.assertTrue(os.path.exists(self.fake.path("/etc/systemd/system/other.slice.d/90-memguard.conf")))
        # P2-1: a slice the system manager does not know (a user manager's, say omp.slice before
        # rig moved it) gets no system drop-in, only a warning; a name that is not a plain
        # *.slice unit name (it becomes a root-written path) fails the policy load
        with open(os.path.join(user_policy, "50-agents.toml"), "w") as f:
            f.write('[oomd]\npressure_kill = ["omp.slice", "mine.slice"]\n')
        r = self.installed()
        self.assertIn("pressure_kill lists mine.slice: not a system-manager slice", r.stderr)
        self.assertFalse(os.path.exists(self.fake.path("/etc/systemd/system/mine.slice.d/90-memguard.conf")))
        self.assertTrue(os.path.exists(self.fake.path("/etc/systemd/system/omp.slice.d/90-memguard.conf")))
        with open(os.path.join(user_policy, "50-agents.toml"), "w") as f:
            f.write('[oomd]\npressure_kill = ["../../../etc/cron.d/x.slice"]\n')
        r = self.fake.install("--dry-run")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("oomd.pressure_kill: '../../../etc/cron.d/x.slice' is not a slice unit name", r.stderr)

    def test_legacy_mem_guard_swap_drain_is_removed(self):
        """R2: the hand-installed swap-drain and its hourly timer are removed (disable --now,
        rm), then the table installs PR #21's gated drain and its 10-min timer."""
        self.fake.write("/usr/local/sbin/swap-drain", LEGACY_HEADER, 0o755)
        self.fake.write(
            "/etc/systemd/system/swap-drain.timer", "[Unit]\nDescription=Hourly stale-swap drain (mem-guard)\n"
        )
        self.fake.write("/etc/systemd/system/swap-drain.service", "[Unit]\nDescription=Fold swap (mem-guard)\n")
        self.fake.mark("enabled.swap-drain.timer")  # the legacy timer was enabled and running
        self.fake.mark("active.swap-drain.timer")
        self.fake.mark("active.swap-drain")  # a drain run by the legacy timer is in flight (the stub strips .service)
        r = self.fake.install("--dry-run")
        self.assertEqual(r.returncode, 3)
        self.assertIn("- /usr/local/sbin/swap-drain (legacy mem-guard.sh)", r.stdout)
        self.assertEqual(self.fake.read("/usr/local/sbin/swap-drain"), LEGACY_HEADER, "dry run removes nothing")
        r = self.installed()
        for line in (
            "- /usr/local/sbin/swap-drain (legacy mem-guard.sh)",
            "- /etc/systemd/system/swap-drain.timer (legacy mem-guard.sh)",
            "- /etc/systemd/system/swap-drain.service (legacy mem-guard.sh)",
        ):
            self.assertIn(line, r.stdout)
        calls = self.fake.calls()
        self.assertIn("systemctl disable --now swap-drain.timer", calls)
        self.assertLess(
            calls.index("systemctl disable --now swap-drain.timer"),
            calls.index("systemctl enable --now swap-drain.timer"),
        )
        # P3-2: the legacy service (a drain in flight) is stopped and waited for before its
        # files go — a `swapoff` must not run on under a unit whose file was just deleted
        self.assertIn("systemctl stop swap-drain.service", calls)
        self.assertLess(
            calls.index("systemctl stop swap-drain.service"), calls.index("systemctl enable --now swap-drain.timer")
        )
        self.assertFalse(os.path.exists(os.path.join(self.fake.state, "active.swap-drain")))
        for marker in ("enabled.swap-drain.timer", "active.swap-drain.timer"):
            self.assertTrue(
                os.path.exists(os.path.join(self.fake.state, marker)),
                f"{marker}: the 10-min timer must survive a reboot",
            )
        with open(os.path.join(MODULE, "swap-drain")) as f:
            self.assertEqual(self.fake.read("/usr/local/sbin/swap-drain"), f.read())
        with open(os.path.join(MODULE, "swap-drain.timer")) as f:
            self.assertEqual(self.fake.read("/etc/systemd/system/swap-drain.timer"), f.read())
        self.assertIn("nothing to change", self.installed().stdout)
        self.assertEqual(self.fake.status().returncode, 0)

    def test_no_plain_swapoff_timer_shipped(self):
        for src, dst, _ in shipped_files():
            with open(os.path.join(MODULE, src)) as f:
                self.assertNotIn("swapoff -a", f.read(), src)
        for name in ("install.sh", "status.sh", "files.sh"):
            with open(os.path.join(MODULE, name)) as f:
                self.assertNotIn("swapoff -a", f.read(), name)
        with open(os.path.join(MODULE, "swap-drain.timer")) as f:
            timer = f.read()
        self.assertIn("OnUnitActiveSec=10min", timer)
        self.assertIn("OnBootSec=10min", timer)
        with open(os.path.join(MODULE, "swap-drain.service")) as f:
            service = f.read()
        self.assertIn("SuccessExitStatus=10 11 12", service)
        self.assertIn("TimeoutStopSec=90", service)

    def test_drain_trigger_keys_render_and_load(self):
        self.installed()
        sys.path.insert(0, MODULE)
        import tomllib

        import memguard_swap

        rendered = self.fake.read("/etc/memguard/memguard.toml")
        swap = tomllib.loads(rendered)["swap"]
        self.assertEqual((swap["trigger"], swap["trigger_stable_s"], swap["trigger_retry_min"]), (True, 300, 10))
        cfg = memguard_swap.load_config(self.fake.path("/etc/memguard/memguard.toml"))
        self.assertEqual(cfg["trigger_stable_s"], 300)
        self.assertIn("trigger_stable_s = 300", rendered)

    def test_profile_options_render_into_memguard_toml(self):
        """The profile's [modules.memguard] tables (UBUNTU_TWEAK_MODULE_CONFIG) are laid over the
        shipped memguard.toml by the install and by --check alike; the rootless status resolves
        the owner the install rendered into memguard.service."""
        options = {
            "UBUNTU_TWEAK_MODULE_CONFIG": json.dumps({"warn": {"low_avail_pct": 33}, "swap": {"trigger_stable_s": 120}})
        }
        r = self.fake.install(**options)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        import tomllib

        data = tomllib.loads(self.fake.read("/etc/memguard/memguard.toml"))
        self.assertEqual(data["warn"]["low_avail_pct"], 33)
        self.assertEqual(data["swap"]["trigger_stable_s"], 120)
        self.assertEqual(data["swap"]["user"], self.fake.user)
        self.assertIn(
            f'subject.user === "{self.fake.user}"', self.fake.read("/etc/polkit-1/rules.d/50-memguard-swap-drain.rules")
        )
        self.assertIn(
            f"--policy-dir /home/{self.fake.user}/.config/memguard/policy.d",
            self.fake.read("/etc/systemd/system/memguard.service"),
        )
        self.assertIn(f"usermod -aG memguard {self.fake.user}", self.fake.calls())
        self.assertEqual(self.fake.status(**options).returncode, 0)
        # no options: the check sees the 33 as drift from the shipped value
        r = self.fake.install("--check")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("-low_avail_pct = 33", r.stdout)
        # rootless (no SUDO_USER): the same owner, the same options, no false drift
        env = self.fake.env(**options)
        del env["SUDO_USER"]
        r = subprocess.run([STATUS], env=env, capture_output=True, text=True, timeout=180)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = subprocess.run([INSTALL, "--check"], env=env, capture_output=True, text=True, timeout=180)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "memguard: nothing to change"), r.stderr)
        # the owner's membership is what status checks
        self.fake.mark("group.memguard", "memguard:x:990:worker\n")
        r = subprocess.run([STATUS], env=env, capture_output=True, text=True, timeout=180)
        self.assertEqual(r.returncode, 3)
        self.assertIn(f"~ {self.fake.user} not in group memguard", r.stdout)

    def test_the_retired_per_user_override_table_is_reported_not_dropped_silently(self):
        self.fake.write(
            f"/home/{self.fake.user}/.config/ubuntu-tweaks/config.toml",
            "[modules.memguard.config.warn]\nlow_avail_pct = 33\n",
        )
        r = self.fake.install("--check")
        self.assertIn("[modules.memguard.config] is no longer read", r.stderr)
        self.assertIn("[modules.memguard.<section>]", r.stderr)
        self.fake.write(f"/home/{self.fake.user}/.config/ubuntu-tweaks/config.toml", "[modules.other]\nx = 1\n")
        self.assertNotIn("no longer read", self.fake.install("--check").stderr)

    def test_the_apply_hints_name_ubuntu_tweak_not_a_bare_install(self):
        """A bare install.sh renders the shipped options, undoing the profile's: the hints point
        at the command that hands them over."""
        r = self.fake.install("--dry-run")
        self.assertIn("apply with: ubuntu-tweak apply --commit", r.stdout)
        self.assertIn("renders the shipped options", r.stdout)
        self.fake.install()
        self.fake.write("/etc/memguard/memguard.toml", "# drifted\n")
        r = self.fake.status()
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("apply with: ubuntu-tweak apply --commit", r.stdout)

    def test_a_bad_option_exits_1_before_anything_is_written(self):
        for options in (
            {"swap": {"user": "root"}},
            {"swap": {"nope": 1}},
            {"warn": {"low_avail_pct": "high"}},
            {"wrong": {}},
        ):
            r = self.fake.install(UBUNTU_TWEAK_MODULE_CONFIG=json.dumps(options))
            self.assertEqual(r.returncode, 1, (options, r.stdout, r.stderr))
            self.assertIn("memguard:", r.stderr)
            self.assertFalse(os.path.exists(self.fake.path("/etc/memguard/memguard.toml")), options)

    def test_dialog_restarted_when_its_code_or_protocol_changes(self):
        self.installed()
        for path in ("/usr/local/libexec/memguard/dialog", "/usr/local/lib/memguard/memguard_proto.py"):
            self.fake.write(path, "# stale\n", 0o755)
            self.fake.clear_calls()
            self.installed()
            calls = self.fake.calls()
            self.assertIn(f"systemctl --user -M {self.fake.user}@ daemon-reload", calls, path)
            self.assertIn(f"systemctl --user -M {self.fake.user}@ restart memguard-dialog.service", calls, path)
        self.fake.clear_calls()
        self.installed()
        self.assertFalse(any("restart memguard-dialog" in c for c in self.fake.calls()))

    def test_every_shipped_file_has_installed_by_header(self):
        files = shipped_files()
        names = [src for src, _, _ in files]
        for required in (
            "memguard.py",
            "memguard_proto.py",
            "memguard_swap.py",
            "memguard-dialog.py",
            "memguard-dialog.service",
            "docker-name",
            "tmp-reaper",
            "tmp-reaper.service",
            "tmp-reaper.timer",
            "93-memguard-reclaim.sysctl.conf",
            "92-memguard.sysctl.conf",
            "earlyoom.default",
            "oomd/-.slice.conf",
            "oomd/oomd.conf",
            "docker-limited.slice",
            "logrotate",
            "swap-drain",
            "swap-drain.service",
            "swap-drain.timer",
            "50-memguard-swap-drain.rules",
            "memguard.service",
            "memguard.toml",
            "memguard",
            "policy.d/00-protected.toml",
        ):
            self.assertIn(required, names)
        for src, dst, mode in files:
            with open(os.path.join(MODULE, src)) as f:
                head = [f.readline(), f.readline()]
            self.assertTrue(
                any(
                    line.startswith(("# installed by ubuntu-tweaks/memguard", "// installed by ubuntu-tweaks/memguard"))
                    for line in head
                ),
                f"{src}: no installed-by header in the first two lines",
            )
            self.assertIn(mode, ("644", "755"), src)
            self.assertTrue(dst.startswith("/"), dst)
        self.installed()
        for src, dst, _ in files:
            with open(self.fake.path(dst)) as f:
                head = [f.readline(), f.readline()]
            self.assertTrue(any("installed by ubuntu-tweaks/memguard" in line for line in head), dst)

    def test_tmp_reaper_shipped_timer_enabled_and_dry_run_printed(self):
        r = self.installed()
        self.assertEqual(stat.S_IMODE(os.stat(self.fake.path("/usr/local/sbin/tmp-reaper")).st_mode), 0o755)
        self.assertEqual(
            self.fake.read("/etc/sysctl.d/93-memguard-reclaim.conf").count("vm.watermark_boost_factor = 0"), 1
        )
        self.assertIn("systemctl enable --now tmp-reaper.timer", self.fake.calls())
        self.assertIn("tmp-reaper: dry-run: would delete 0 entries", r.stdout)
        self.assertFalse(any("tmp-reaper" in c and "start" in c for c in self.fake.calls()), "never a real reap")

    def test_root_fixes_absorbed_files_removed(self):
        fixes = os.path.join(self.fake.home, ".cache", "omp-supervisor", "root-fixes")
        os.makedirs(fixes)
        for name in (
            "mem-guard.sh",
            "mem-sentinel.py",
            "mem-sentinel.service",
            "install-sentinel.sh",
            "swap-hygiene2.sh",
            "tmp-reaper.sh",
            "apply.sh",
        ):
            with open(os.path.join(fixes, name), "w") as f:
                f.write("# old\n")
        r = self.fake.install("--dry-run")
        self.assertIn(
            "- /home/" + self.fake.user + "/.cache/omp-supervisor/root-fixes/mem-guard.sh (absorbed)", r.stdout
        )
        self.assertTrue(os.path.exists(os.path.join(fixes, "mem-guard.sh")))
        self.installed()
        for name in (
            "mem-guard.sh",
            "mem-sentinel.py",
            "mem-sentinel.service",
            "install-sentinel.sh",
            "swap-hygiene2.sh",
            "tmp-reaper.sh",
        ):
            self.assertFalse(os.path.exists(os.path.join(fixes, name)), name)
        self.assertTrue(os.path.exists(os.path.join(fixes, "apply.sh")), "not ours")

    def test_swap_hygiene_fixes_stay_until_v2_is_live(self):
        fixes = os.path.join(self.fake.home, ".cache", "omp-supervisor", "root-fixes")
        os.makedirs(fixes)
        for name in ("swap-hygiene2.sh", "tmp-reaper.sh"):
            with open(os.path.join(fixes, name), "w") as f:
                f.write("# old\n")
        self.fake.mark("sysctl.vm.watermark_boost_factor", "15000\n")
        self.installed()
        for name in ("swap-hygiene2.sh", "tmp-reaper.sh"):
            self.assertTrue(os.path.exists(os.path.join(fixes, name)), name)

    def test_usage_and_root_check(self):
        r = self.fake.install("--bogus")
        self.assertEqual(r.returncode, 2)
        r = subprocess.run([INSTALL], env={**self.fake.env(), "MEMGUARD_ROOT": ""}, capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("run with sudo", r.stderr)

    def test_never_signals_a_process_by_pattern(self):
        """R5: the installer and status stop services through systemctl only."""
        for name in ("install.sh", "status.sh", "files.sh"):
            with open(os.path.join(MODULE, name)) as f:
                text = f.read()
            for bad in ("pkill", "killall", "kill -", "kill $", 'kill "', "pgrep"):
                self.assertNotIn(bad, text, f"{name}: {bad}")

    def test_check_is_quiet_exit_0_when_installed_and_never_writes(self):
        self.installed()
        before = sorted(
            (os.path.relpath(os.path.join(d, f), self.fake.root), os.stat(os.path.join(d, f)).st_mtime_ns)
            for d, _, names in os.walk(self.fake.root)
            for f in names
        )
        r = self.fake.install("--check")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "memguard: nothing to change"), r.stderr)
        after = sorted(
            (os.path.relpath(os.path.join(d, f), self.fake.root), os.stat(os.path.join(d, f)).st_mtime_ns)
            for d, _, names in os.walk(self.fake.root)
            for f in names
        )
        self.assertEqual(after, before)

    def test_check_is_drift_with_a_diff_and_no_apply_footer(self):
        r = self.fake.install("--check")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn(
            "+ " + self.fake.root + "/etc/memguard/memguard.toml (new",
            r.stdout.replace("+ /", "+ " + self.fake.root + "/"),
        )
        self.assertNotIn("apply with", r.stdout)
        self.installed()
        with open(self.fake.path("/usr/local/sbin/swap-drain"), "a") as f:
            f.write("# local edit\n")
        os.chmod(self.fake.path("/etc/memguard/memguard.toml"), 0o600)
        r = self.fake.install("--check")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("-# local edit", r.stdout)
        self.assertIn("mode 600 -> 644", r.stdout)
        self.assertEqual(self.installed().returncode, 0)  # a real install repairs it
        self.assertEqual(self.fake.install("--check").returncode, 0)

    def test_install_writes_a_stamp_with_mode_sha256_and_path_of_every_file(self):
        r = self.installed()
        stamp_path = self.fake.path("/etc/memguard/installed.sha256")
        self.assertIn("installed /etc/memguard/installed.sha256", r.stdout)
        self.assertEqual(stat.S_IMODE(os.stat(stamp_path).st_mode), 0o644)
        with open(stamp_path) as f:
            lines = f.read().splitlines()
        table = [entry for entry in shipped_files() if entry[1] != "/etc/memguard/installed.sha256"]
        self.assertEqual(
            len(lines),
            len(table) + len([c for c in os.listdir(self.fake.path("/etc/systemd/system/-.slice.d")) if False]),
        )
        recorded = {line.split(" ", 2)[2]: line.split(" ", 2)[:2] for line in lines}
        for _, dst, mode in table:
            mode_found, digest = recorded[self.fake.path(dst)]
            self.assertEqual(mode_found, mode, dst)
            with open(self.fake.path(dst), "rb") as f:
                self.assertEqual(digest, hashlib.sha256(f.read()).hexdigest(), dst)

    @unittest.skipIf(os.geteuid() == 0, "root can read the hidden directory")
    def test_check_trusts_the_stamp_only_for_the_polkit_rules_directory(self):
        self.installed()
        rules_d = self.fake.path("/etc/polkit-1/rules.d")
        os.chmod(rules_d, 0)
        self.addCleanup(os.chmod, rules_d, 0o755)
        r = self.fake.install("--check")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "memguard: nothing to change"), r.stderr)
        # a stamp that does not carry the rule's rendering vouches for nothing
        stamp = self.fake.path("/etc/memguard/installed.sha256")
        with open(stamp) as f:
            text = f.read()
        with open(stamp, "w") as f:
            f.write("\n".join(line for line in text.splitlines() if "rules.d" not in line) + "\n")
        r = self.fake.install("--check")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("not readable without sudo and the install stamp does not vouch for it", r.stdout)
        os.remove(stamp)
        self.assertEqual(self.fake.install("--check").returncode, 3)

    @unittest.skipIf(os.geteuid() == 0, "root can read mode-000 files")
    def test_the_stamp_does_not_mask_an_unreadable_file_in_a_readable_directory(self):
        self.installed()
        for dst in ("/usr/local/bin/memguard", "/etc/polkit-1/rules.d/50-memguard-swap-drain.rules"):
            target = self.fake.path(dst)
            os.chmod(target, 0)
            r = self.fake.install("--check")
            os.chmod(target, 0o755 if dst.endswith("memguard") else 0o644)
            self.assertEqual(r.returncode, 3, (dst, r.stdout, r.stderr))
            self.assertIn(dst, r.stdout)

    def test_a_real_install_without_a_root_override_needs_root(self):
        if os.geteuid() == 0:
            self.skipTest("root may install")
        r = self.fake.run(INSTALL, MEMGUARD_ROOT="")
        self.assertEqual(r.returncode, 1)
        self.assertIn("run with sudo", r.stderr)

    def test_unknown_flag_is_a_usage_error(self):
        self.assertEqual(self.fake.install("--bogus").returncode, 2)


class Status(Case):
    def test_status_detects_drift_exit_3(self):
        self.installed()
        r = self.fake.status()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("memguard status: ok", r.stdout)
        self.fake.write("/etc/sysctl.d/92-memguard.conf", "# installed by ubuntu-tweaks/memguard\nvm.swappiness = 60\n")
        r = self.fake.status()
        self.assertEqual(r.returncode, 3)
        self.assertIn("~ /etc/sysctl.d/92-memguard.conf", r.stdout)
        self.installed()
        os.chmod(self.fake.path("/usr/local/sbin/swap-drain"), 0o644)
        r = self.fake.status()
        self.assertEqual(r.returncode, 3)
        self.assertIn("~ /usr/local/sbin/swap-drain (mode 644, want 755)", r.stdout)
        self.installed()
        os.unlink(self.fake.path("/etc/logrotate.d/memguard"))
        r = self.fake.status()
        self.assertEqual(r.returncode, 3)
        self.assertIn("? /etc/logrotate.d/memguard (missing)", r.stdout)

    def test_status_units_inactive_or_disabled(self):
        self.installed()
        self.fake.unmark("active.memguard")
        r = self.fake.status()
        self.assertEqual(r.returncode, 3)
        self.assertIn("~ memguard.service inactive", r.stdout)
        self.fake.mark("active.memguard")
        self.fake.unmark("enabled.tmp-reaper.timer")
        r = self.fake.status()
        self.assertEqual(r.returncode, 3)
        self.assertIn("~ tmp-reaper.timer disabled", r.stdout)
        self.fake.mark("enabled.tmp-reaper.timer")
        self.fake.unmark("enabled.global.memguard-dialog")
        r = self.fake.status()
        self.assertEqual(r.returncode, 3)
        self.assertIn("~ memguard-dialog.service not globally enabled", r.stdout)

    def test_status_group_membership(self):
        self.installed()
        self.fake.mark("group.memguard", "memguard:x:990:someone-else\n")
        r = self.fake.status()
        self.assertEqual(r.returncode, 3)
        self.assertIn(f"~ {self.fake.user} not in group memguard", r.stdout)

    def test_status_watermark_boost_and_legacy_header(self):
        self.installed()
        self.fake.mark("sysctl.vm.watermark_boost_factor", "15000\n")
        r = self.fake.status()
        self.assertEqual(r.returncode, 3)
        self.assertIn("~ vm.watermark_boost_factor = 15000 (want 0)", r.stdout)
        self.fake.unmark("sysctl.vm.watermark_boost_factor")
        self.fake.write("/usr/local/sbin/swap-drain", LEGACY_HEADER, 0o755)
        r = self.fake.status()
        self.assertEqual(r.returncode, 3)
        self.assertIn("~ legacy swap-drain", r.stdout)

    def test_status_mem_sentinel_present(self):
        self.user_class()
        self.installed()
        self.fake.write("/usr/local/sbin/mem-sentinel", "#!/usr/bin/env python3\n", 0o755)
        r = self.fake.status()
        self.assertEqual(r.returncode, 3)
        self.assertIn("~ mem-sentinel still installed", r.stdout)

    def test_status_rm_not_gnu_warns_only(self):
        self.installed()
        self.fake.stub("rm", RM_UUTILS)
        r = self.fake.status()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("! rm is not GNU coreutils: tmp-reaper's --one-file-system is a no-op", r.stdout)

    def test_status_docker_restart_pending(self):
        self.fake.write("/etc/docker/daemon.json", "{}\n")
        self.fake.mark("docker.installed")
        self.fake.mark("docker.ps", "abc\ndef\n")
        self.fake.mark("docker.parents", "docker-limited.slice\n\n")
        self.installed()
        r = self.fake.status()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("docker: restart pending (1 of 2 containers outside docker-limited.slice)", r.stdout)
        self.fake.mark("docker.parents", "docker-limited.slice\ndocker-limited.slice\n")
        r = self.fake.status()
        self.assertNotIn("restart pending", r.stdout)
        os.unlink(self.fake.path("/etc/docker/daemon.json"))
        self.fake.write("/etc/docker/daemon.json", "{}\n")
        r = self.fake.status()
        self.assertEqual(r.returncode, 3)
        self.assertIn("~ /etc/docker/daemon.json: no cgroup-parent", r.stdout)


if __name__ == "__main__":
    unittest.main()
