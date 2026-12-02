"""Planner for modules of source kind ``system``: root-installed files and kernel modules.

Accessed via: planner discovery (``apply`` / ``status`` / ``init``) calls ``build(ctx, backend)``.

Assumptions: the module's own ``check`` command is the source of truth for "installed and
matching" (spec, *Source kinds*); it must be read-only and run without root. Its protocol is
exit 0 = satisfied, ``DRIFT_EXIT`` (3) = drift, anything else = the checker itself broke, which
raises ``ActionFailed`` with the module's name and output rather than planning a reinstall on a
guess. ``argv[0]`` of both commands is resolved inside the module directory (never ``$PATH``)
and both run with it as the working directory. ``run()`` executes the install command through
``sudo`` (not when already root, and not at all for ``[source] root = false``) with the terminal
attached, so the installer's diff is visible. The merged ``[modules.<name>]`` options (without
``enabled``) reach ``check``, ``preview`` and ``install`` as JSON in ``UBUNTU_TWEAK_MODULE_CONFIG``, carried
by ``env`` so sudo's ``env_reset`` keeps it; they are visible in ``ps`` and in sudo's log, so a module
option is never a secret. Installer exit ``NEEDS_MANUAL_EXIT`` (10) is a ``ManualStepRequired``, exit ``EX_TEMPFAIL``
(75) a ``Transient`` (retried with backoff).
Nothing the action prints or journals repeats an option value (``describe()``, ``display()`` and every failure
message show the names only), and ``describe()`` is English whatever the terminal's language: ``status --json``
carries it as data.

Public API:

- ``build(ctx, backend, *, process=None) -> list[Action]``: one ``SystemModuleAction``
  per enabled ``system`` module (module default < profile < machine overlay); disabled modules
  produce nothing. ``backend`` is unused: system modules do not touch dconf.
- ``SystemModuleAction(manifest, display_root, *, process=None, module_config=None)``: kind
  ``system-module``, phase ``SYSTEM``, ``needs_root`` from ``[source] root``, scope = module name.
  Commands go through ``process.Process`` (the one runner; its ``elevate`` adds ``sudo --`` unless
  root) so tests pass a ``FakeProcess``-style double. ``describe()`` appends the manifest's optional
  ``preview`` output (computed once).
"""

from __future__ import annotations

import json
import shlex
import textwrap
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from ubuntu_tweaks import ui
from ubuntu_tweaks.actions import EX_TEMPFAIL, Action, ActionFailed, ManualStepRequired, Phase, Transient
from ubuntu_tweaks.context import Context
from ubuntu_tweaks.extension import tilde_text
from ubuntu_tweaks.manifest import Fallback, Manifest, SourceKind, module_defaults
from ubuntu_tweaks.identity import MODULE_CONFIG_ENV
from ubuntu_tweaks.profile import module_config_json
from ubuntu_tweaks.process import CommandError, Process
from ubuntu_tweaks.settings import SettingsBackend

CHECK_TIMEOUT_SECONDS = 60
DRIFT_EXIT = 3
NEEDS_MANUAL_EXIT = 10  # an installer's "I cannot finish without you": reported, not a failure
MISSING_EXIT = 127  # Process.query's answer for a binary that does not exist
UNRUNNABLE_EXIT = 126  # ... for one that cannot be executed (no exec bit, permission denied)
TIMEOUT_EXIT = 124  # ... for a command that outlived its timeout
_OUTPUT_TAIL_LINES = 10
_OUTLOOK_TIMEOUT_SECONDS = 20
PREVIEW_ROWS = 6  # lines of an installer's own preview that `status` shows before it folds the rest


@dataclass(frozen=True)
class _Preview:
    """What the manifest's ``preview`` command said: its lines, or why there are none."""

    rows: tuple[str, ...] = ()
    manual: bool = False  # exit 10 without saying why
    failed: str = ""  # "exit N: first stderr line" when the command failed otherwise


def _tail(text: str | None) -> str:
    lines = (text or "").strip().splitlines()[-_OUTPUT_TAIL_LINES:]
    return "\n".join(f"    {line}" for line in lines)


def _strip_carrier(argv: Sequence[str]) -> tuple[list[str], str]:
    """``argv`` without the ``env UBUNTU_TWEAK_MODULE_CONFIG=<json>`` carrier, and the option names it carried.
    The values are never shown: an option may hold an account name or a token."""
    shown = list(argv)
    names = ""
    for index, part in enumerate(shown):
        if part.startswith(f"{MODULE_CONFIG_ENV}="):
            start = index - 1 if index and shown[index - 1] == "env" else index
            del shown[start : index + 1]
            try:
                names = ", ".join(sorted(json.loads(part.partition("=")[2])))
            except (ValueError, TypeError):
                names = ""
            break
    return shown, names


def _redacted(argv: Sequence[str]) -> str:
    """The command line of ``argv`` for a message: what ``_strip_carrier`` leaves, never an option value."""
    return shlex.join(_strip_carrier(argv)[0])


def _shown_word(word: str) -> str:
    """One word of a displayed command: shell-quoted, with the home directory as an unquoted ``~``."""
    short = tilde_text(word)
    if short == word:
        return shlex.quote(word)
    return "~" + shlex.quote(short[1:]) if len(short) > 1 else "~"


class SystemModuleAction(Action):
    phase = Phase.SYSTEM
    kind = "system-module"

    def __init__(
        self,
        manifest: Manifest,
        display_root: Path,
        *,
        process: Process | None = None,
        module_config: str | None = None,
    ) -> None:
        self.scope = manifest.name
        self.key = f"system-module:{manifest.name}"
        self.needs_root = manifest.source.root
        self.stall_seconds = manifest.stall_seconds
        self._manifest = manifest
        self._display_root = display_root
        self._process = process or Process()
        self._module_config = module_config
        self._preview_result: _Preview | None = None

    def step_name(self) -> str:
        return f"run {self._manifest.name}"

    def outlook(self) -> str:
        """The first line of the manifest's read-only ``outlook`` command, or ``""`` (none declared, or it failed:
        the line is a convenience of ``status``, never a reason to fail it)."""
        command = self._manifest.source.outlook
        if not command:
            return ""
        result = self._process.query(
            self._argv(command), timeout=_OUTLOOK_TIMEOUT_SECONDS, cwd=self._manifest.directory
        )
        lines = result.stdout.strip().splitlines() if result.ok else []
        return lines[0] if lines else ""

    def _argv(self, command: Sequence[str]) -> list[str]:
        directory = self._manifest.directory
        argv = [str(directory / command[0]), *command[1:]]
        if self._module_config is None:
            return argv
        # `env` carries the options through sudo, whose env_reset would drop a plain environment variable.
        return ["env", f"{MODULE_CONFIG_ENV}={self._module_config}", *argv]

    def _install_argv(self) -> list[str]:
        argv = self._argv(self._manifest.source.install)
        if not self.needs_root:
            return argv
        try:
            return self._process.elevate(argv)
        except CommandError as error:
            raise ActionFailed(f"{self._manifest.name}: {error}") from error

    def _shown_argv(self) -> list[str]:
        try:
            shown = self._install_argv()
        except ActionFailed:
            shown = ["sudo", "--", *self._argv(self._manifest.source.install)]  # run() reports the missing helper
        for index, part in enumerate(shown):
            try:
                shown[index] = str(Path(part).relative_to(self._display_root))
            except ValueError:
                continue
            break
        return shown

    def _fallbacks_text(self) -> str:
        return "".join(
            f"\n        fallback{'' if fallback.root else ' (no root)'}: {shlex.join(fallback.install)}"
            for fallback in self._manifest.fallbacks
        )

    def _argv_and_options(self) -> tuple[list[str], str]:
        """The installer command without the option carrier, and the option names it carried."""
        return _strip_carrier(self._shown_argv())

    def _preview_lines(self, say: Callable[..., str]) -> list[str]:
        """The preview as lines, relative indentation kept (a diff's context, a nested list); ``say`` words the
        two cases without a preview (``ui.t`` for the terminal, ``ui.english`` for the data forms)."""
        result = self._preview()
        if result.manual:
            return [say("module.preview_manual")]
        if result.failed:
            return [say("module.preview_failed", detail=result.failed)]
        return textwrap.dedent("\n".join(row.rstrip() for row in result.rows if row.strip())).splitlines()

    def describe(self) -> str:
        """English whatever the terminal's language: ``status --json`` carries it as data."""
        shown, names = self._argv_and_options()
        options = f" [options: {names}]" if names else ""
        text = "".join(f"\n        {line}" for line in self._preview_lines(ui.english))
        return f"run {self._manifest.name}: {shlex.join(shown)}{options}" + text + self._fallbacks_text()

    def display(self, *, full: bool = True) -> str:
        """The terminal form: the option names on their own line, the preview's lines with their relative
        indentation (a diff's context, a nested list), and in the short form of ``status`` only the first
        ``PREVIEW_ROWS`` of them."""
        shown, names = self._argv_and_options()
        command = " ".join(_shown_word(part) for part in shown)  # a profile module's script sits under $HOME
        lines = [ui.t("module.run", module=self._manifest.name, command=command)]
        if names:
            lines.append(f"  {ui.t('module.options', names=names)}")
        preview = self._preview_lines(ui.t)
        if not full and len(preview) > PREVIEW_ROWS:
            hidden = len(preview) - PREVIEW_ROWS
            preview = [*preview[:PREVIEW_ROWS], ui.t("module.more_lines", n=hidden, module=self._manifest.name)]
        lines += [f"  {line}" for line in preview]
        lines += [f"  {line.strip()}" for line in self._fallbacks_text().lstrip("\n").splitlines()]
        return "\n".join(lines)

    def _preview(self) -> _Preview:
        """What the installer would do, from the manifest's read-only ``preview`` command. Run once per action
        (``describe()`` is called several times per run). A failing preview carries its first stderr line and
        never fails the plan; exit 10 is the module protocol's "needs a manual step", which a preview cannot
        show beforehand."""
        command = self._manifest.source.preview
        if not command:
            return _Preview()
        if self._preview_result is not None:
            return self._preview_result
        result = self._process.query(self._argv(command), timeout=CHECK_TIMEOUT_SECONDS, cwd=self._manifest.directory)
        if result.returncode == 0:
            self._preview_result = _Preview(rows=tuple(result.stdout.rstrip().splitlines()))
        else:
            first = next((line for line in result.stderr.splitlines() if line.strip()), "").strip()
            manual = result.returncode == NEEDS_MANUAL_EXIT and not first
            failed = "" if manual else f"exit {result.returncode}: {first or 'no output'}"
            self._preview_result = _Preview(manual=manual, failed=failed)
        return self._preview_result

    def check(self) -> bool:
        name = self._manifest.name
        argv = self._argv(self._manifest.source.check)
        result = self._process.query(argv, timeout=CHECK_TIMEOUT_SECONDS, cwd=self._manifest.directory)
        if result.returncode == 0:
            return True
        if result.returncode == DRIFT_EXIT:
            return False
        if result.returncode == TIMEOUT_EXIT:
            raise ActionFailed(f"{name}: check {_redacted(argv)} did not finish within {CHECK_TIMEOUT_SECONDS}s")
        if result.returncode in (MISSING_EXIT, UNRUNNABLE_EXIT):
            detail = _tail(result.stderr)
            raise ActionFailed(f"{name}: cannot run check {_redacted(argv)}" + (f"\n{detail}" if detail else ""))
        output = _tail(result.stderr) or _tail(result.stdout)
        raise ActionFailed(
            f"{name}: check {_redacted(argv)} crashed (exit {result.returncode}, expected 0 or {DRIFT_EXIT})"
            + (f"\n{output}" if output else "")
        )

    def run(self) -> None:
        self._execute(self._install_argv())

    def _redacted_error(self, error: CommandError) -> str:
        """``str(error)`` without the options: ``Process.execute`` quotes the whole command line, carrier included."""
        text = str(error)
        if self._module_config is None:
            return text
        return text.replace(f"{MODULE_CONFIG_ENV}={self._module_config}", f"{MODULE_CONFIG_ENV}=<options>")

    def _execute(self, argv: list[str]) -> None:
        try:
            self._process.execute(argv, cwd=self._manifest.directory)
        except CommandError as error:
            if error.returncode == NEEDS_MANUAL_EXIT:
                hint = f": {self._manifest.manual}" if self._manifest.manual else ""
                raise ManualStepRequired(
                    f"{self._manifest.name}: the installer needs a manual step (exit {NEEDS_MANUAL_EXIT}; "
                    f"its output above says which){hint}"
                ) from error
            if error.returncode == EX_TEMPFAIL:
                raise Transient(f"{self._manifest.name}: {self._redacted_error(error)}") from error
            raise ActionFailed(f"{self._manifest.name}: {self._redacted_error(error)}") from error

    def alternatives(self) -> Sequence[Action]:
        return [_FallbackInstall(self, fallback) for fallback in self._manifest.fallbacks]

    def run_fallback(self, fallback: Fallback) -> None:
        argv = self._argv(fallback.install)
        if fallback.root:
            try:
                argv = self._process.elevate(argv)
            except CommandError as error:
                raise ActionFailed(f"{self._manifest.name}: {error}") from error
        self._execute(argv)


class _FallbackInstall(Action):
    """A ``[[fallback]]`` installer of a system module (spec, *Reconcile and failover*): it only runs; whether it
    worked is the module's own ``check`` through the primary action."""

    phase = Phase.SYSTEM
    kind = "system-module-fallback"

    def __init__(self, primary: SystemModuleAction, fallback: Fallback) -> None:
        self.scope = primary.scope
        self.needs_root = fallback.root
        self._primary = primary
        self._fallback = fallback

    def describe(self) -> str:
        return self._fallback.description or f"fallback {shlex.join(self._fallback.install)}"

    def check(self) -> bool:
        return self._primary.check()

    def run(self) -> None:
        self._primary.run_fallback(self._fallback)


def outlooks(ctx: Context, *, process: Process | None = None) -> list[tuple[str, str]]:
    """``(module, line)`` for every enabled, selected system module that declares an ``outlook`` command and has one."""
    found: list[tuple[str, str]] = []
    for action in _actions(ctx, process):
        if ctx.selects(action.scope) and (line := action.outlook()):
            found.append((action.scope, line))
    return found


def build(ctx: Context, backend: SettingsBackend, *, process: Process | None = None) -> list[Action]:
    return list(_actions(ctx, process))


def _actions(ctx: Context, process: Process | None) -> list[SystemModuleAction]:
    manifests = ctx.manifests()
    config = ctx.profile.load_config(module_defaults(manifests))
    return [
        SystemModuleAction(
            manifest,
            ctx.repo_root,
            process=process,
            module_config=module_config_json(config, manifest.name, manifest.source.repo),
        )
        for manifest in manifests
        if manifest.source.kind is SourceKind.SYSTEM and config.module_enabled(manifest.name)
    ]
