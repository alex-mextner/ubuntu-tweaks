"""``ubuntu-tweak machine``: which machine this is and where each setting comes from. Read-only.

Accessed via: ``bin/ubuntu-tweak machine [--machine NAME] [--only a,b]``.

Prints the machine name and how it was detected, whether the profile and the machine overlay
exist, and for each module setting, panel file and linked file whether it comes from the
shared profile or the machine overlay. Public API: ``register(subparsers)``,
``run(ctx, args) -> int`` and ``render(ctx) -> str`` (the report, for tests).
"""

from __future__ import annotations

import argparse
import json

from ubuntu_tweaks import ui
from ubuntu_tweaks.context import Context
from ubuntu_tweaks.manifest import module_defaults
from ubuntu_tweaks.profile import Config, Layer, Profile, TomlValue

_LAYER_LABEL: dict[Layer, str] = {"module": "module default", "shared": "shared", "overlay": "overlay"}


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "machine",
        help="show the detected machine and whether each setting comes from the shared profile or the overlay",
    )
    parser.set_defaults(handler=run)


def _header(profile: Profile) -> list[str]:
    source = "--machine" if profile.machine_source == "flag" else "/etc/hostname"
    lines = [f"machine:  {profile.machine} (from {source})"]
    lines.append(f"profile:  {profile.root} ({'present' if profile.exists else 'missing: module defaults only'})")
    if profile.has_overlay:
        lines.append(f"overlay:  {profile.overlay_dir} (present)")
    else:
        lines.append(f"overlay:  {profile.overlay_dir} (absent: shared profile only)")
    return lines


def _module_names(ctx: Context, config: Config) -> tuple[list[str], set[str]]:
    """The modules to list (known manifests plus names only the config mentions, within the selection) and the
    names that have a manifest."""
    known = {manifest.name for manifest in ctx.manifests()}
    configured = {path[1] for path in config.origins if len(path) > 2 and path[0] == "modules"}
    ctx.require_modules(known)
    return [name for name in sorted(known | configured) if ctx.selects(name)], known


def _module_lines(ctx: Context, config: Config) -> list[str]:
    names, known = _module_names(ctx, config)
    lines = ["", "modules:"]
    for name in names:
        note = "" if name in known else " (no such module)"
        state = "enabled" if config.module_enabled(name) else "disabled"
        lines.append(f"  {name}: {state} ({_LAYER_LABEL[config.origin('modules', name, 'enabled') or 'module']}){note}")
        for path, layer in sorted(config.origins.items()):
            if path[:2] == ("modules", name) and path != ("modules", name, "enabled"):
                lines.append(f"    {'.'.join(path[2:])} = {_format(config.get(*path))} ({_LAYER_LABEL[layer]})")
    return lines


def _format(value: TomlValue | None) -> str:
    return json.dumps(value, default=str, ensure_ascii=False)


_PLAIN_BUNDLE_ORIGIN = {"both": "overlay over shared (key-level)", "overlay": "overlay", "shared": "shared"}


def _panel_lines(profile: Profile) -> list[str]:
    lines = ["", "settings bundles:"]
    origins = _bundle_origins(profile)
    lines += [f"  {name}: {_PLAIN_BUNDLE_ORIGIN[origin]}" for name, origin in origins.items()]
    if not origins:
        lines.append("  (none)")
    return lines


def _file_lines(profile: Profile) -> list[str]:
    lines = ["", "linked files:"]
    files = profile.files()
    for entry in files:
        origin = "overlay (shadows shared)" if entry.shadows else entry.origin
        lines.append(f"  ~/{entry.rel}: {origin}")
    if not files:
        lines.append("  (none)")
    return lines


def _toml_origin(shared: bool, overlay: bool) -> str:
    if shared and overlay:
        return "shared + overlay (lists unioned)"
    return "overlay" if overlay else "shared" if shared else "none"


def _root_lines(profile: Profile) -> list[str]:
    return [
        "",
        f"packages.toml: {_toml_origin(profile.packages_toml.is_file(), profile.overlay_packages_toml.is_file())}",
        f"system.toml:   {_toml_origin(profile.system_toml.is_file(), profile.overlay_system_toml.is_file())}",
        f"units.toml:    {_toml_origin(profile.units_toml.is_file(), profile.overlay_units_toml.is_file())}",
    ]


_OPTION_ROWS = 6  # option rows per module before the rest is folded (apt-sources has dozens)


def _bundle_origins(profile: Profile) -> dict[str, str]:
    """Bundle name -> ``both`` (an overlay bundle over a shared one), ``overlay`` or ``shared``."""
    origins: dict[str, set[str]] = {}
    for bundle in profile.bundle_files():
        origins.setdefault(bundle.name, set()).add(bundle.origin)
    return {
        name: "both" if found == {"shared", "overlay"} else "overlay" if "overlay" in found else "shared"
        for name, found in sorted(origins.items())
    }


def _rich_header(profile: Profile) -> list[str]:
    source = ui.t("machine.from_flag" if profile.machine_source == "flag" else "machine.from_hostname")
    where = str(profile.root) if profile.exists else f"{profile.root} ({ui.t('machine.profile_missing')})"
    overlay = f"{profile.overlay_dir} ({ui.t('machine.present' if profile.has_overlay else 'machine.overlay_absent')})"
    rows = [
        (ui.t("header.machine"), f"{profile.machine} ({source})"),
        (ui.t("header.profile"), where),
        (ui.t("machine.overlay_label"), overlay),
    ]
    return [ui.heading("ubuntu-tweak " + ui.t("machine.title")), *ui.kv(rows)]


def _rich_block(title_key: str) -> list[str]:
    return ["", ui.heading(ui.t(title_key)), *ui.wrap(ui.t(title_key + ".what"), indent=2)]


def _rich_modules(ctx: Context, config: Config) -> list[str]:
    names, known = _module_names(ctx, config)
    size = max((len(name) for name in names), default=0)
    lines = _rich_block("machine.modules")
    for name in names:
        if config.module_enabled(name):
            state = ui.badge("ok", label=ui.t("machine.enabled"))
        else:
            state = ui.style("- " + ui.t("machine.disabled"), "dim")
        layer = ui.t(f"machine.layer.{config.origin('modules', name, 'enabled') or 'module'}")
        note = "" if name in known else " " + ui.style(f"({ui.t('machine.no_module')})", "yellow")
        lines.append(f"  {ui.pad(name, size)}  {ui.pad(state, 12)} {ui.style(f'({layer})', 'dim')}{note}")
        options = [
            (path, layer_name)
            for path, layer_name in sorted(config.origins.items())
            if path[:2] == ("modules", name) and path != ("modules", name, "enabled")
        ]
        # names only: a value may be an account name or a token; `--plain machine` is the script view and has them
        for path, layer_name in options[:_OPTION_ROWS]:
            text = f"{'.'.join(path[2:])} ({ui.t('machine.layer.' + layer_name)})"
            lines += ui.wrap(text, first="      ", names=("dim",))
        if len(options) > _OPTION_ROWS:
            lines += ui.wrap(
                ui.t("machine.options_more", n=len(options) - _OPTION_ROWS), first="      ", names=("dim",)
            )
    return lines


def _rich_bundles(profile: Profile) -> list[str]:
    lines = _rich_block("machine.bundles")
    origins = _bundle_origins(profile)
    size = max((len(name) for name in origins), default=0)
    lines += [
        f"  {ui.pad(name, size)}  {ui.style(ui.t('machine.bundle.' + origin), 'dim')}"
        for name, origin in origins.items()
    ]
    if not origins:
        lines.append("  " + ui.style(ui.t("machine.list.none"), "dim"))
    return lines


def _rich_files(profile: Profile) -> list[str]:
    files = profile.files()
    shadowing = [entry for entry in files if entry.shadows]
    overlay = sum(entry.origin == "overlay" for entry in files)
    lines = _rich_block("machine.files")
    if not files:
        return [*lines, "  " + ui.style(ui.t("machine.files.none"), "dim")]
    summary = ui.t("machine.files.summary", n=len(files), shared=len(files) - overlay, overlay=overlay)
    lines.append("  " + ui.style(summary, "cyan"))
    if shadowing:
        lines.append("  " + ui.t("machine.files.shadowing"))
        lines += [f"    ~/{entry.rel}" for entry in shadowing]
    lines.append("  " + ui.style(ui.t("machine.files.full"), "dim"))
    return lines


def _rich_lists(profile: Profile) -> list[str]:
    rows = [
        ("packages.toml", profile.packages_toml, profile.overlay_packages_toml),
        ("system.toml", profile.system_toml, profile.overlay_system_toml),
        ("units.toml", profile.units_toml, profile.overlay_units_toml),
    ]
    lines = _rich_block("machine.lists")
    for name, shared, overlay in rows:
        found = (shared.is_file(), overlay.is_file())
        key = "both" if all(found) else "overlay" if found[1] else "shared" if found[0] else "none"
        lines.append(f"  {ui.pad(name, 13)} {ui.style(ui.t('machine.list.' + key), 'dim')}")
    return lines


def _render_rich(ctx: Context, config: Config) -> str:
    profile = ctx.profile
    lines = _rich_header(profile)
    lines += _rich_modules(ctx, config)
    lines += _rich_bundles(profile)
    lines += _rich_files(profile)
    lines += _rich_lists(profile)
    return "\n".join(lines)


def render(ctx: Context) -> str:
    profile = ctx.profile
    config = profile.load_config(module_defaults(ctx.manifests()))
    if ui.rich():
        return _render_rich(ctx, config)
    lines = _header(profile)
    lines += _module_lines(ctx, config)
    lines += _panel_lines(profile)
    lines += _file_lines(profile)
    lines += _root_lines(profile)
    return "\n".join(lines)


def run(ctx: Context, args: argparse.Namespace) -> int:
    print(render(ctx))
    return 0
