"""The one place that decides which ``gsettings`` / ``dconf`` runs and which GSettings backend is acceptable.

Accessed via: ``process`` (every child it starts), ``settings`` (``GioBackend`` start-up and ``dconf dump``),
``capture.system_scan.default_runner``, ``commands.doctor`` and ``planners.gsettings_hygiene``.

Why: agent shells put Homebrew's ``bin`` before ``/usr/bin``, so a bare ``gsettings`` is Homebrew's build. It has no
dconf backend module, falls back to GKeyfile and writes ``~/.config/glib-2.0/settings/keyfile`` while the desktop
reads dconf. A change made that way looks applied and is never seen. So the engine never resolves these tools
through ``PATH``, and never lets Gio run on the keyfile backend.

Public API:

- ``TRUSTED_DIR`` (``/usr/bin``; tests patch this module attribute), ``TOOLS`` (``gsettings``, ``dconf``), ``KEYFILE_STORE`` (``~``-relative path of the
  stray store).
- ``trusted_tool(name, directory=None) -> str | None``: the executable in ``directory`` (default ``TRUSTED_DIR``), else ``None``.
  There is no fallback to ``PATH``.
- ``child_env(env=None) -> dict[str, str]``: a copy of ``env`` (default: ours) with ``GSETTINGS_BACKEND=dconf``
  unless it is ``memory`` (the scratch backend tests use).
- ``prepare(argv, env=None) -> (argv, env | None)``: for ``gsettings`` / ``dconf`` the
  argv with the trusted absolute path and ``child_env``; ``FileNotFoundError`` when the tool is not in the trusted
  directory. Any other argv comes back unchanged with ``env`` as given, so callers apply it to every command.
- ``backend_problem(backend_type_name) -> str | None``: why a GSettings backend (its GType name, e.g.
  ``GKeyfileSettingsBackend``) must not be used, or ``None`` for dconf and memory.
- ``UntrustedBackendError`` (exit 5): raised by ``GioBackend`` with that explanation.
- ``stray_keyfile(home) -> Path | None``: the keyfile store when it exists.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path

from ubuntu_tweaks.errors import ExitCode, UbuntuTweakError

TRUSTED_DIR = Path("/usr/bin")
TOOLS = frozenset({"gsettings", "dconf"})
KEYFILE_STORE = Path(".config/glib-2.0/settings/keyfile")

_ACCEPTED_BACKENDS = frozenset({"DConfSettingsBackend", "GMemorySettingsBackend"})


class UntrustedBackendError(UbuntuTweakError):
    """Gio would store settings somewhere other than the user's dconf."""

    exit_code = ExitCode.REFUSED


def trusted_tool(name: str, directory: Path | None = None) -> str | None:
    candidate = (TRUSTED_DIR if directory is None else directory) / name
    return str(candidate) if candidate.is_file() and os.access(candidate, os.X_OK) else None


def child_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    environment = dict(os.environ if env is None else env)
    if environment.get("GSETTINGS_BACKEND") != "memory":
        environment["GSETTINGS_BACKEND"] = "dconf"
    return environment


def prepare(argv: Sequence[str], env: Mapping[str, str] | None = None) -> tuple[list[str], Mapping[str, str] | None]:
    if not argv or argv[0] not in TOOLS:
        return list(argv), env
    resolved = trusted_tool(argv[0])
    if resolved is None:
        raise FileNotFoundError(f"{argv[0]}: not installed in {TRUSTED_DIR} (package dconf-cli / libglib2.0-bin)")
    return [resolved, *argv[1:]], child_env(env)


def backend_problem(backend_type_name: str) -> str | None:
    if backend_type_name in _ACCEPTED_BACKENDS:
        return None
    return (
        f"GSettings would use {backend_type_name}, not dconf: changes would land in "
        f"~/{KEYFILE_STORE} (or nowhere), and the desktop would never see them. "
        "Unset GSETTINGS_BACKEND, or run ubuntu-tweak from a shell whose PATH does not put Homebrew's glib first "
        "(the distro tools are /usr/bin/gsettings and /usr/bin/dconf)."
    )


def stray_keyfile(home: Path) -> Path | None:
    path = home / KEYFILE_STORE
    return path if path.is_file() else None
