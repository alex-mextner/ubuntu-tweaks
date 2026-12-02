# Output wording and report hardening of the `ubuntu-tweak` CLI

Part of the `ubuntu-tweak` CLI ([docs/specs/ubuntu-tweak-cli.md](ubuntu-tweak-cli.md), *Output*: Request 14, and
*Show*).

## Translated wording

The `capture` report keeps its own en+ru wording table,
`ubuntu_tweaks/capture/wording.py` (headings, table headers, notes, the translated rule reasons and the class help
`class_help()`): under `--lang ru` / `UBUNTU_TWEAK_LANG=ru` only the interactive output is Russian, while piped and
`--plain` text and the `--report` markdown file stay English, byte for byte.
`--lang ru` translates the interactive layout of `status`, `apply`, `init`, `update`, `doctor`, `list`,
`machine`, `bundles`, `capture` and every per-kind reason, badge word, error hint and table header (the two tables
are checked for the same keys by `tests/test_ui.py`; `capture` keeps its own table in `capture/wording.py`). Only
the interactive layout is translated: piped and `--plain` text stays English whatever the language (`ui.local`
picks the wording), and so do identifiers (class, key and module names), the output of a module's own preview
script and the text of the markdown `--report`. Module option values are never printed, only their names
(`[options: repo]` in plain text, `options: repo` interactively).

## Report text of `show`

A nan or infinite number is printed as text (`nan (не конечное число)`), never an error. Every text of the report (values,
key names, labels, ssh error) has its control characters (ESC, newlines, C1, bidi overrides) written as `\x1b`-style
escapes in all three formats, so a hostile value of another machine cannot drive the terminal. Covered by
`tests/test_show.py`.
