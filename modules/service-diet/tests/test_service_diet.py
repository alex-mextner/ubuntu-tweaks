"""service-diet against a staged root (SERVICE_DIET_ROOT) with a stateful fake systemctl and lpstat on PATH."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1]
SCRIPT = MODULE / "service-diet"

# Mirrors what systemctl does to the staged tree: `mask` makes the /dev/null symlink the module reads back, `disable
# --now` flips the state file. FAKE_STATE holds {"units": {name: {enabled, active}}, "dependents": {name: [names]}}.
FAKE_SYSTEMCTL = """\
#!/usr/bin/python3 -B
import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write("systemctl " + " ".join(args) + "\\n")
args = [word for word in args if word != "--"]
state_path = os.environ["FAKE_STATE"]
state = json.load(open(state_path))
units = state["units"]
root = os.environ["FAKE_ROOT"]

def masked(name):
    return os.path.islink(f"{root}/etc/systemd/system/{name}")

def save():
    json.dump(state, open(state_path, "w"))

if args[0] == "is-enabled":
    code, lines = 0, []
    for name in args[1:]:
        if masked(name):
            lines.append("masked"); code = 1
        elif name not in units:
            lines.append("not-found"); code = 1
        elif units[name]["enabled"]:
            lines.append("enabled")
        else:
            lines.append("disabled"); code = 1
    if os.environ.get("FAKE_ISENABLED_SHORT"):
        lines = lines[:-1]
    print("\\n".join(lines))
    sys.exit(code)
if args[0] == "is-active":
    lines = ["active" if args[i] in units and units[args[i]]["active"] else "inactive" for i in range(1, len(args))]
    print("\\n".join(lines))
    sys.exit(0 if all(line == "active" for line in lines) else 3)
if args[0] == "list-dependencies":
    name = args[-1]
    if os.environ.get("FAKE_DEPS_FAIL"):
        sys.stderr.write("Failed to get properties\\n")
        sys.exit(1)
    print(name)
    for dep in state.get("dependents", {}).get(name, []) + ["multi-user.target", "graphical.target"]:
        print("  " + dep)
    sys.exit(0)
if os.environ.get("FAKE_FAIL") == args[0]:
    sys.stderr.write("Failed to " + args[0] + " unit\\n")
    sys.exit(1)
if args[0] == "disable":
    assert args[1] == "--now", args
    units[args[2]]["enabled"] = False
    units[args[2]]["active"] = False
    save()
elif args[0] == "stop":
    units[args[1]]["active"] = False
    save()
elif args[0] == "mask":
    link = f"{root}/etc/systemd/system/{args[1]}"
    os.makedirs(os.path.dirname(link), exist_ok=True)
    os.symlink("/dev/null", link)
else:
    sys.stderr.write("unexpected systemctl " + " ".join(args) + "\\n")
    sys.exit(2)
"""

FAKE_LPSTAT = """\
#!/usr/bin/python3 -B
import os, sys
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write("lpstat " + " ".join(sys.argv[1:]) + "\\n")
out = os.environ.get("FAKE_LPSTAT_OUT", "")
if os.environ.get("FAKE_LOCALIZED") == "1" and os.environ.get("LC_ALL") != "C":  # a German lpstat
    out = out.replace("device for ", "Ger\\u00e4t f\\u00fcr ")
sys.stdout.write(out)
quiet = "lpstat: No destinations added.\\n"
if os.environ.get("FAKE_LOCALIZED") == "1" and os.environ.get("LC_ALL") != "C":
    quiet = "lpstat: Keine Ziele hinzugef\\u00fcgt.\\n"
err = os.environ.get("FAKE_LPSTAT_ERR", quiet if not out else "")
sys.stderr.write(err)
sys.exit(int(os.environ.get("FAKE_LPSTAT_CODE", "0" if out else "1")))
"""

MUTATING = ("systemctl disable", "systemctl mask", "systemctl stop")
TRIO = ["ModemManager.service", "avahi-daemon.service", "avahi-daemon.socket"]


class Staged(unittest.TestCase):
    """This PC: ModemManager, avahi (service+socket) and cups-browsed enabled and active."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "root"
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for name, text in (("systemctl", FAKE_SYSTEMCTL), ("lpstat", FAKE_LPSTAT)):
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        self.log = self.tmp / "log"
        self.log.write_text("")
        self.state_file = self.tmp / "state.json"
        self.env_extra = {}
        self.state = {
            "units": {},
            "dependents": {
                "avahi-daemon.service": ["cups-browsed.service"],
                "avahi-daemon.socket": ["avahi-daemon.service"],
            },
        }
        for name in (*TRIO, "cups-browsed.service", "cups.service"):
            self.add_unit(name)
        self.save()

    def add_unit(self, name, *, enabled=True, active=True, installed=True):
        if installed:
            path = self.root / "usr/lib/systemd/system" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("[Unit]\n")
        self.state["units"][name] = {"enabled": enabled, "active": active}

    def save(self):
        self.state_file.write_text(json.dumps(self.state))

    trio = True  # most tests are about the avahi units, which are opt-in: give them that list unless one is passed

    def run_script(self, command, **options):
        if self.trio and "disable" not in options:
            options = {"disable": TRIO, **options}
        env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "SERVICE_DIET_ROOT": str(self.root),
            "UBUNTU_TWEAK_MODULE_CONFIG": json.dumps(options),
            "FAKE_LOG": str(self.log),
            "FAKE_STATE": str(self.state_file),
            "FAKE_ROOT": str(self.root),
            **self.env_extra,
        }
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), command], env=env, capture_output=True, text=True, timeout=60
        )

    def calls(self, *prefixes):
        return [line for line in self.log.read_text().splitlines() if line.startswith(prefixes or ("",))]

    def masked(self, name):
        link = self.root / "etc/systemd/system" / name
        return link.is_symlink() and os.readlink(link) == "/dev/null"

    def live(self, name):
        return json.loads(self.state_file.read_text())["units"][name]


class Converge(Staged):
    def test_the_explicit_avahi_list_without_cups_browsed_converges(self):
        self.state["dependents"] = {}  # cups-browsed is not enabled here
        self.save()
        self.assertEqual(self.run_script("check").returncode, 3)
        result = self.run_script("install")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        for name in TRIO:
            self.assertTrue(self.masked(name), name)
            self.assertEqual(self.live(name), {"enabled": False, "active": False})
        self.assertEqual(self.live("cups-browsed.service"), {"enabled": True, "active": True})
        self.assertEqual(
            self.calls("systemctl disable", "systemctl mask")[:2],
            ["systemctl disable --now -- ModemManager.service", "systemctl mask -- ModemManager.service"],
        )
        check = self.run_script("check")
        self.assertEqual((check.returncode, check.stdout), (0, ""), check.stdout)

    def test_second_install_is_idempotent_and_runs_no_systemctl_change(self):
        self.state["dependents"] = {}
        self.save()
        self.run_script("install")
        self.log.write_text("")
        result = self.run_script("install")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("nothing to change", result.stdout)
        self.assertEqual(self.calls(*MUTATING), [])
        self.assertEqual(self.run_script("plan").stdout.strip(), "nothing to change")

    def test_check_and_plan_are_read_only(self):
        for command in ("check", "status", "plan"):
            self.run_script(command)
        self.assertEqual(self.calls(*MUTATING), [])
        self.assertFalse((self.root / "etc").exists())

    def test_plan_lists_the_commands_and_the_undo(self):
        self.state["dependents"] = {}
        self.save()
        plan = self.run_script("plan")
        self.assertEqual(plan.returncode, 0, plan.stderr)
        self.assertIn(
            "  systemctl disable --now -- avahi-daemon.socket\n  systemctl mask -- avahi-daemon.socket\n", plan.stdout
        )
        self.assertIn("unmask", plan.stdout)

    def test_status_lists_enabled_active_masked_for_every_unit(self):
        status = self.run_script("status").stdout
        self.assertIn("missing ModemManager.service is not enabled: enabled", status)
        self.assertIn("missing ModemManager.service is not active: active", status)
        self.assertIn("missing ModemManager.service is masked: not masked", status)

    def test_units_that_are_not_installed_are_fine(self):
        self.root.joinpath("usr/lib/systemd/system/ModemManager.service").unlink()
        del self.state["units"]["ModemManager.service"]
        self.save()
        self.assertIn("ok      ModemManager.service is not installed", self.run_script("status").stdout)
        self.assertNotIn("ModemManager", self.run_script("plan").stdout)

    def test_masked_but_still_running_is_stopped_not_remasked(self):
        self.state["dependents"] = {}
        self.save()
        link = self.root / "etc/systemd/system/ModemManager.service"
        link.parent.mkdir(parents=True)
        link.symlink_to("/dev/null")
        result = self.run_script("install", disable=["ModemManager.service"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(*MUTATING), ["systemctl stop -- ModemManager.service"])

    def test_failed_systemctl_is_exit_1_with_its_message(self):
        self.state["dependents"] = {}
        self.save()
        self.env_extra = {"FAKE_FAIL": "mask"}
        result = self.run_script("install")
        self.assertEqual(result.returncode, 1)
        self.assertIn("systemctl mask -- ModemManager.service failed (1): Failed to mask unit", result.stderr)


class Refusals(Staged):
    def test_enabled_dependent_blocks_the_unit_and_its_socket_but_not_the_rest(self):
        plan = self.run_script("plan").stdout
        self.assertIn(
            "skip avahi-daemon.service: needs manual: cups-browsed.service (enabled and running) depends on it", plan
        )
        self.assertIn("skip avahi-daemon.socket: needs manual: its counterpart avahi-daemon.service", plan)
        self.assertIn("systemctl disable --now -- ModemManager.service", plan)
        result = self.run_script("install")
        self.assertEqual(result.returncode, 10, result.stderr)
        self.assertIn(
            "needs manual: avahi-daemon.service: cups-browsed.service (enabled and running) depends on it",
            result.stdout,
        )
        self.assertTrue(self.masked("ModemManager.service"))
        self.assertFalse(self.masked("avahi-daemon.service"))
        self.assertFalse(self.masked("avahi-daemon.socket"))
        status = self.run_script("status")
        self.assertEqual(status.returncode, 3)
        self.assertIn("manual  avahi-daemon.service is masked: needs manual", status.stdout)

    def test_dependent_that_is_neither_enabled_nor_running_does_not_block(self):
        self.state["units"]["cups-browsed.service"] = {"enabled": False, "active": False}
        self.save()
        self.assertEqual(self.run_script("install").returncode, 0)
        self.assertTrue(self.masked("avahi-daemon.service"))

    def test_dependent_in_the_disable_list_does_not_block_when_it_may_go(self):
        result = self.run_script("install", disable=[*TRIO, "cups-browsed.service"])
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        for name in (*TRIO, "cups-browsed.service"):
            self.assertTrue(self.masked(name), name)
        self.assertEqual(self.calls("lpstat"), ["lpstat -v"])
        self.assertEqual(self.run_script("check", disable=[*TRIO, "cups-browsed.service"]).returncode, 0)

    def test_cups_browsed_with_a_network_queue_is_refused_and_so_is_avahi(self):
        self.env_extra = {
            "FAKE_LPSTAT_OUT": "device for Office: dnssd://Office._ipp._tcp.local/\ndevice for Pdf: cups-pdf:/\n"
        }
        options = {"disable": [*TRIO, "cups-browsed.service"]}
        result = self.run_script("install", **options)
        self.assertEqual(result.returncode, 10, result.stderr)
        self.assertIn("print queue(s) on the network: Office (dnssd://Office._ipp._tcp.local/)", result.stdout)
        self.assertNotIn("Pdf", result.stdout)
        self.assertFalse(self.masked("cups-browsed.service"))
        self.assertFalse(self.masked("avahi-daemon.service"))
        self.assertTrue(self.masked("ModemManager.service"))

    def test_ipp_queue_and_local_queue(self):
        options = {"disable": ["cups-browsed.service"]}
        self.env_extra = {"FAKE_LPSTAT_OUT": "device for Laser: ipp://192.168.1.5/ipp/print\n"}
        self.assertEqual(self.run_script("install", **options).returncode, 10)
        self.env_extra = {"FAKE_LPSTAT_OUT": "device for Usb: usb://HP/LaserJet\n"}
        self.assertEqual(self.run_script("install", **options).returncode, 0)

    def test_lpstat_failing_for_another_reason_is_not_a_proof(self):
        self.env_extra = {"FAKE_LPSTAT_ERR": "lpstat: Bad file descriptor\n", "FAKE_LPSTAT_CODE": "1"}
        result = self.run_script("install", disable=["cups-browsed.service"])
        self.assertEqual(result.returncode, 10)
        self.assertIn("cannot prove that no network printer is in use", result.stdout)
        self.assertFalse(self.masked("cups-browsed.service"))

    def test_lpstat_is_run_once_for_avahi_and_cups_browsed_and_not_for_other_units(self):
        self.run_script("plan", disable=[*TRIO, "cups-browsed.service"])
        self.assertEqual(self.calls("lpstat"), ["lpstat -v"])
        self.log.write_text("")
        self.run_script("plan", disable=["ModemManager.service"])
        self.assertEqual(self.calls("lpstat"), [])

    def test_socket_alone_does_not_pass_while_its_enabled_service_requires_it(self):
        result = self.run_script("install", disable=["avahi-daemon.socket"])
        self.assertEqual(result.returncode, 10, result.stderr)
        self.assertIn("avahi-daemon.service (enabled and running) depends on it", result.stdout)
        self.assertFalse(self.masked("avahi-daemon.socket"))
        self.assertEqual(self.calls(*MUTATING), [])

    def test_avahi_with_a_dnssd_queue_is_refused_even_without_cups_browsed(self):
        self.state["units"]["cups-browsed.service"] = {"enabled": False, "active": False}
        self.save()
        self.env_extra = {"FAKE_LPSTAT_OUT": "device for Office: dnssd://Office._ipp._tcp.local/\n"}
        result = self.run_script("install")
        self.assertEqual(result.returncode, 10, result.stderr)
        self.assertIn("avahi-daemon.service: print queue(s) on the network: Office", result.stdout)
        self.assertIn("avahi-daemon.socket: print queue(s) on the network: Office", result.stdout)
        self.assertFalse(self.masked("avahi-daemon.service"))
        self.assertFalse(self.masked("avahi-daemon.socket"))
        self.assertTrue(self.masked("ModemManager.service"))

    def test_avahi_without_cups_installed_has_no_queue_to_lose(self):
        self.state["units"]["cups-browsed.service"] = {"enabled": False, "active": False}
        self.save()
        self.root.joinpath("usr/lib/systemd/system/cups.service").unlink()
        (self.bin / "lpstat").unlink()
        self.env_extra = {"PATH": str(self.bin)}  # the machine running the tests may have a real lpstat
        self.assertEqual(self.run_script("install").returncode, 0)
        self.assertTrue(self.masked("avahi-daemon.service"))

    def test_lpstat_missing_while_cups_is_installed_is_not_a_proof(self):
        self.state["units"]["cups-browsed.service"] = {"enabled": False, "active": False}
        self.save()
        (self.bin / "lpstat").unlink()
        self.env_extra = {"PATH": str(self.bin)}  # the machine running the tests may have a real lpstat
        result = self.run_script("install")
        self.assertEqual(result.returncode, 10)
        self.assertIn("cannot prove that no network printer is in use", result.stdout)
        self.assertFalse(self.masked("avahi-daemon.service"))

    def write_nsswitch(self, hosts):
        path = self.root / "etc/nsswitch.conf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"passwd: files\n# hosts: files mdns4 dns\n{hosts}\ngroup: files\n")

    def test_mdns_in_nsswitch_blocks_avahi_unless_the_loss_is_accepted(self):
        self.state["units"]["cups-browsed.service"] = {"enabled": False, "active": False}
        self.save()
        self.write_nsswitch("hosts:          files mdns4_minimal [NOTFOUND=return] dns")
        result = self.run_script("install")
        self.assertEqual(result.returncode, 10, result.stderr)
        self.assertIn("/etc/nsswitch.conf resolves .local names through avahi", result.stdout)
        self.assertIn("allow_mdns_loss = true", result.stdout)
        self.assertFalse(self.masked("avahi-daemon.service"))
        self.assertFalse(self.masked("avahi-daemon.socket"))
        self.assertTrue(self.masked("ModemManager.service"))
        accepted = self.run_script("install", allow_mdns_loss=True)
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)
        self.assertTrue(self.masked("avahi-daemon.service"))

    def test_nsswitch_without_mdns_or_with_it_only_in_a_comment_does_not_block(self):
        self.state["units"]["cups-browsed.service"] = {"enabled": False, "active": False}
        self.save()
        self.write_nsswitch("hosts: files dns  # mdns4_minimal is off")
        self.assertEqual(self.run_script("install").returncode, 0)

    def test_mdns_does_not_matter_for_units_other_than_avahi(self):
        self.write_nsswitch("hosts: files mdns4_minimal dns")
        self.assertEqual(self.run_script("install", disable=["ModemManager.service"]).returncode, 0)

    def test_probes_run_in_the_c_locale_so_a_translated_lpstat_still_passes_the_guard(self):
        self.env_extra = {"FAKE_LOCALIZED": "1", "LC_ALL": "de_DE.UTF-8", "LANGUAGE": "de", "LANG": "de_DE.UTF-8"}
        options = {"disable": ["cups-browsed.service"]}
        quiet = self.run_script("install", **options)
        self.assertEqual(quiet.returncode, 0, quiet.stdout + quiet.stderr)
        self.assertTrue(self.masked("cups-browsed.service"))
        self.env_extra["FAKE_LPSTAT_OUT"] = "device for Office: ipp://printer.local/ipp/print\n"
        (self.root / "etc/systemd/system/cups-browsed.service").unlink()
        self.state["units"]["cups-browsed.service"] = {"enabled": True, "active": True}
        self.save()
        busy = self.run_script("install", **options)
        self.assertEqual(busy.returncode, 10, busy.stdout + busy.stderr)
        self.assertIn("print queue(s) on the network: Office", busy.stdout)

    def test_a_different_number_of_enabled_states_is_an_error_not_a_guess(self):
        self.env_extra = {"FAKE_ISENABLED_SHORT": "1"}
        result = self.run_script("plan")
        self.assertEqual(result.returncode, 1)
        self.assertIn("`systemctl is-enabled` printed 0 state(s) for 1 unit(s)", result.stderr)
        self.assertEqual(self.calls(*MUTATING), [])

    def test_masked_but_running_and_blocked_marks_the_active_fact_manual(self):
        self.add_unit("foo.service")
        self.state["dependents"]["ModemManager.service"] = ["foo.service"]
        self.save()
        link = self.root / "etc/systemd/system/ModemManager.service"
        link.parent.mkdir(parents=True)
        link.symlink_to("/dev/null")
        status = self.run_script("status", disable=["ModemManager.service"])
        self.assertEqual(status.returncode, 3)
        self.assertIn(
            "manual  ModemManager.service is not active: needs manual: foo.service (enabled and running)", status.stdout
        )
        self.assertIn("ok      ModemManager.service is masked", status.stdout)

    def test_a_running_dependent_blocks_even_when_it_is_not_enabled(self):
        self.add_unit("static.service", enabled=False, active=True)
        self.state["dependents"]["ModemManager.service"] = ["static.service"]
        self.save()
        result = self.run_script("install", disable=["ModemManager.service"])
        self.assertEqual(result.returncode, 10, result.stderr)
        self.assertIn("static.service (running) depends on it", result.stdout)
        self.assertFalse(self.masked("ModemManager.service"))
        self.assertEqual(self.calls(*MUTATING), [])

    def test_an_enabled_but_stopped_dependent_blocks_and_a_stopped_disabled_one_does_not(self):
        self.add_unit("later.service", enabled=True, active=False)
        self.state["dependents"]["ModemManager.service"] = ["later.service"]
        self.save()
        plan = self.run_script("plan", disable=["ModemManager.service"]).stdout
        self.assertIn("later.service (enabled) depends on it", plan)
        self.state["units"]["later.service"] = {"enabled": False, "active": False}
        self.save()
        self.assertEqual(self.run_script("install", disable=["ModemManager.service"]).returncode, 0)

    def test_dependents_are_listed_with_all_so_chains_are_followed(self):
        self.run_script("plan", disable=["ModemManager.service"])
        listing = self.calls("systemctl list-dependencies")
        self.assertEqual(len(listing), 1)
        self.assertIn("--reverse --all", listing[0])

    def test_state_changing_calls_end_options_with_double_dash(self):
        self.run_script("install", disable=["ModemManager.service"])
        self.assertEqual(
            self.calls(*MUTATING),
            ["systemctl disable --now -- ModemManager.service", "systemctl mask -- ModemManager.service"],
        )

    def queue_blocks(self, uri):
        self.env_extra = {"FAKE_LPSTAT_OUT": f"device for Q: {uri}\n"}
        plan = self.run_script("plan", disable=["cups-browsed.service"]).stdout
        return "skip cups-browsed.service: needs manual: print queue(s) on the network" in plan

    def test_only_known_local_queues_are_local_everything_else_is_network(self):
        network = [
            "hp:/net/HP_LaserJet?zc=HP1234",
            "hp:/par/HP_LaserJet",
            "hpfax:/net/HP_LaserJet",
            "bjnp://192.168.1.9/",
            "bjnp://printer.local:8611",
            "bjnp://usb-looking-host/",
            "dnssd://Office._ipp._tcp.local/",
            "ipp://10.0.0.1/ipp/print",
            "ipps://printer/ipp/print",
            "socket://10.0.0.2:9100",
            "lpd://10.0.0.3/queue",
            "ippusb://HP%20Laser/ipp/print",
            "usb://printer.local/x",
            "mystery://thing",
        ]
        local = [
            "usb://HP/LaserJet?serial=1",
            "hp:/usb/HP_LaserJet?serial=1",
            "hpfax:/usb/HP_LaserJet",
            "file:/dev/null",
            "parallel:/dev/lp0",
            "serial:/dev/ttyS0?baud=9600",
            "cups-pdf:/",
        ]
        for uri in network:
            with self.subTest(network=uri):
                self.assertTrue(self.queue_blocks(uri))
        for uri in local:
            with self.subTest(local=uri):
                self.assertFalse(self.queue_blocks(uri))

    def test_lpstat_output_that_cannot_be_read_is_not_a_proof(self):
        self.env_extra = {"FAKE_LPSTAT_OUT": "something else entirely\n"}
        plan = self.run_script("plan", disable=["cups-browsed.service"]).stdout
        self.assertIn("unexpected `lpstat -v` line", plan)

    def test_a_local_unit_file_in_etc_is_left_alone(self):
        local = self.root / "etc/systemd/system/ModemManager.service"
        local.parent.mkdir(parents=True)
        local.write_text("[Unit]\n")
        result = self.run_script("install", disable=["ModemManager.service"])
        self.assertEqual(result.returncode, 10)
        self.assertIn("is a file of its own", result.stdout)
        self.assertEqual(local.read_text(), "[Unit]\n")
        self.assertEqual(self.calls(*MUTATING), [])

    def test_dependents_that_cannot_be_listed_fail_instead_of_guessing(self):
        self.env_extra = {"FAKE_DEPS_FAIL": "1"}
        result = self.run_script("plan")
        self.assertEqual(result.returncode, 1)
        self.assertIn("cannot list what depends on", result.stderr)
        self.assertEqual(self.calls(*MUTATING), [])


class Options(Staged):
    trio = False  # these tests exercise the built-in default, not the explicit list

    def assert_refused(self, **options):
        for command in ("check", "status", "plan", "install"):
            result = self.run_script(command, **options)
            self.assertEqual(result.returncode, 1, (command, result.stdout, result.stderr))
        self.assertEqual(self.calls(*MUTATING), [])
        return result.stderr

    def test_keep_wins_over_disable_by_unit_name_not_suffix(self):
        message = self.assert_refused(disable=["cups.socket"])
        self.assertIn("refusing to disable cups.socket", message)
        self.assertIn("snapd.service", message)

    def test_every_default_keep_is_refused(self):
        for unit in ("bluetooth.service", "cups.service", "snapd.service", "NetworkManager.service", "snapd.socket"):
            self.assertIn("refusing", self.assert_refused(disable=[unit]), unit)

    def test_cups_browsed_is_not_kept_by_cups(self):
        self.assertEqual(self.run_script("plan", disable=["cups-browsed.service"]).returncode, 0)

    def test_the_default_disable_list_is_modemmanager_only(self):
        plan = self.run_script("plan").stdout
        self.assertIn("systemctl disable --now -- ModemManager.service\n  systemctl mask -- ModemManager.service", plan)
        self.assertNotIn("avahi", plan)
        self.assertNotIn("cups-browsed", plan)
        self.assertEqual(self.run_script("install").returncode, 0)
        self.assertEqual(self.run_script("check").returncode, 0)  # enabled with the defaults is never permanent drift
        self.assertEqual(self.calls("lpstat"), [])
        self.assertFalse(self.masked("avahi-daemon.service"))

    def test_the_default_disable_list_can_clash_with_a_keep_of_the_profile(self):
        self.assertIn("ModemManager.service", self.assert_refused(keep=["ModemManager.service"]))

    def test_a_replaced_keep_lets_the_default_keeps_go_only_when_the_profile_says_so(self):
        result = self.run_script("plan", keep=["snapd.service"], disable=["bluetooth.service"])
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_allow_mdns_loss_must_be_a_bool(self):
        self.assertIn("allow_mdns_loss must be true or false", self.assert_refused(allow_mdns_loss="yes"))

    def test_unknown_option_and_wrong_types(self):
        self.assertIn("unknown option", self.assert_refused(mask=True))
        self.assertIn("must be a list", self.assert_refused(disable="ModemManager.service"))
        self.assertIn("must be a list", self.assert_refused(keep=[1]))
        self.assertIn("not a unit name", self.assert_refused(disable=["ModemManager"]))
        self.assertIn("not a unit name", self.assert_refused(disable=["../etc/passwd.service"]))
        self.assertIn("not a unit name", self.assert_refused(disable=["--now.service"]))
        self.assertIn("not a unit name", self.assert_refused(disable=["-f.service"]))

    def test_empty_disable_means_nothing_to_do(self):
        result = self.run_script("plan", disable=[])
        self.assertEqual(result.stdout.strip(), "nothing to change")
        self.assertEqual(self.run_script("check", disable=[]).returncode, 0)

    def test_usage(self):
        self.assertEqual(self.run_script("frobnicate").returncode, 2)


if __name__ == "__main__":
    unittest.main()
