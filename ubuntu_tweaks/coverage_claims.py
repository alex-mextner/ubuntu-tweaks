"""``[[coverage_claim]]``: the item ids a module writes for its current options count as ``tracked`` (spec, *Coverage*).

Accessed via: ``manifest.parse_manifest`` (``parse_claims``), ``coverage_rules.load_rules`` (``claim_rules``, once per
enabled module and scan) and ``profile_check`` (``patterns``).

A module whose files depend on the profile's options (one ``.sources`` file and one pin per enabled repository, the
container slice named by an option) cannot list them in its ``module.toml``, so a profile used to list them by hand in
its ``coverage.toml`` and keep that list in step with ``machine.toml``. A claim names them from the options instead:

.. code-block:: toml

    [[coverage_claim]]
    option = "sources"                                   # one claim per entry of [modules.<m>.sources.<name>]
    match = ["etc:/etc/apt/sources.list.d/{name}.sources"]
    defaults = { enabled = true }                        # what an entry that does not say counts as
    when = ["enabled"]                                   # every one of these keys is set (see below)

- ``match``: item-id templates. ``{key}`` is the option ``key`` of the claimed scope: the whole ``[modules.<m>]`` table,
  or, with ``option``, each entry of that option (a table of tables, whose ``{name}`` is the table's key, or a list of
  tables that each have a ``name``). A key the scope lacks falls back to ``defaults``.
- ``when``: every key listed must be *set* (present, not ``false`` and not ``""``); ``when_any``: at least one.
- A value that is not a plain word (letters, digits and ``._+@-``) claims nothing: a value is never a glob.

Assumptions: pure computation on the merged option table of ``Config``; the result is one ``tracked`` rule of the
module layer per module, so a profile or machine rule still overrides it, like any module rule.

Public API: ``Claim``, ``parse_claims(tables, where) -> tuple[Claim, ...]``,
``claimed_ids(claim, options) -> list[str]``, ``claim_rules(owner, claims, options) -> list[Rule]``,
``patterns(claim) -> tuple[str, ...]`` (the templates with every ``{key}`` as ``*``).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from ubuntu_tweaks.coverage import Coverage, Layer, Rule
from ubuntu_tweaks.errors import ConfigError
from ubuntu_tweaks.profile import TomlValue

_ALLOWED = ("match", "option", "defaults", "when", "when_any")
_PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_]*)\}")
_WORD = re.compile(r"[A-Za-z0-9._+@-]+")


@dataclass(frozen=True)
class Claim:
    match: tuple[str, ...]
    option: str | None = None
    defaults: Mapping[str, TomlValue] = field(default_factory=dict)
    when: tuple[str, ...] = ()
    when_any: tuple[str, ...] = ()


def _names(entry: Mapping[str, TomlValue], key: str, label: str) -> tuple[str, ...]:
    value = entry.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ConfigError(f"{label}: '{key}' must be a list of option names")
    return tuple(str(item) for item in value)


def parse_claims(tables: Sequence[Mapping[str, TomlValue]], where: str) -> tuple[Claim, ...]:
    """Validate the ``[[coverage_claim]]`` tables of one ``module.toml``; every error names ``where`` and the number."""
    claims: list[Claim] = []
    for number, entry in enumerate(tables, 1):
        label = f"{where} [[coverage_claim]] #{number}"
        unknown = sorted(set(entry) - set(_ALLOWED))
        if unknown:
            raise ConfigError(f"{label}: unknown key(s) {', '.join(unknown)}; allowed: {', '.join(_ALLOWED)}")
        match = entry.get("match")
        if not isinstance(match, list) or not match or not all(isinstance(item, str) and item for item in match):
            raise ConfigError(f"{label}: 'match' must be a non-empty list of item-id templates")
        option = entry.get("option")
        if option is not None and not (isinstance(option, str) and option):
            raise ConfigError(f"{label}: 'option' must be the name of an option")
        defaults = entry.get("defaults", {})
        if not isinstance(defaults, dict):
            raise ConfigError(f"{label}: 'defaults' must be a table")
        for template in map(str, match):
            if "{" in _PLACEHOLDER.sub("", template) or "}" in _PLACEHOLDER.sub("", template):
                raise ConfigError(
                    f"{label}: malformed placeholder in {template!r}: write {{key}} with lowercase letters, digits and _"
                )
            if option is None and "name" in _PLACEHOLDER.findall(template) and "name" not in defaults:
                raise ConfigError(f"{label}: {{name}} needs 'option' (it is the name of an entry of that option)")
        claims.append(
            Claim(
                tuple(map(str, match)),
                option,
                dict(defaults),
                _names(entry, "when", label),
                _names(entry, "when_any", label),
            )
        )
    return tuple(claims)


def _set(value: TomlValue | None) -> bool:
    return value is not None and value is not False and value != ""


def _scopes(claim: Claim, options: Mapping[str, TomlValue]) -> list[Mapping[str, TomlValue]]:
    if claim.option is None:
        return [options]
    entries = options.get(claim.option)
    if isinstance(entries, dict):
        return [{**table, "name": name} for name, table in entries.items() if isinstance(table, dict)]
    if isinstance(entries, list):
        return [table for table in entries if isinstance(table, dict) and isinstance(table.get("name"), str)]
    return []


def _filled(template: str, values: Mapping[str, TomlValue]) -> str | None:
    words: dict[str, str] = {}
    for key in _PLACEHOLDER.findall(template):
        value = values.get(key)
        if not isinstance(value, str) or not _WORD.fullmatch(value) or value in (".", ".."):
            return None
        words[key] = value
    return _PLACEHOLDER.sub(lambda found: words[found.group(1)], template)


def claimed_ids(claim: Claim, options: Mapping[str, TomlValue]) -> list[str]:
    """The item ids ``claim`` names for ``options`` (the module's merged ``[modules.<name>]`` table)."""
    found: list[str] = []
    for scope in _scopes(claim, options):
        values = {**claim.defaults, **scope}
        if not all(_set(values.get(key)) for key in claim.when):
            continue
        if claim.when_any and not any(_set(values.get(key)) for key in claim.when_any):
            continue
        found += [path for template in claim.match if (path := _filled(template, values)) is not None]
    return found


def claim_rules(owner: str, claims: Sequence[Claim], options: Mapping[str, TomlValue]) -> list[Rule]:
    """One ``tracked`` rule of the module layer holding every id the module's claims name now (none: no rule)."""
    ids = list(dict.fromkeys(item for claim in claims for item in claimed_ids(claim, options)))
    return [Rule(tuple(ids), Coverage.TRACKED, "", Layer.MODULE, owner)] if ids else []


def patterns(claim: Claim) -> tuple[str, ...]:
    """The templates with every ``{key}`` as ``*``: what ``coverage --check-profile`` holds against the item schemes."""
    return tuple(_PLACEHOLDER.sub("*", template) for template in claim.match)
