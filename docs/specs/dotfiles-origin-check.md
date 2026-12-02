# Origin check and discovery budget of the `dotfiles` and `rig` modules

Part of the `ubuntu-tweak` CLI ([docs/specs/ubuntu-tweak-cli.md](ubuntu-tweak-cli.md), *Profile discovery*, the
`dotfiles` module and the `rig` module).

## The origin of an existing checkout

**Verified before anything is fetched.** With `repo` set, a checkout whose `remote.origin.url` is another repository (`same_repo`: URL spellings and case are ignored) is
`needs manual: <dir> has origin <url>, not <repo>; run git -C <dir> remote set-url origin <repo>, or fix the
repo option` in `install.sh` (exit 10, nothing fetched or linked), the same line in `--plan` (exit 0), and drift
in `--check`. Without `repo` a checkout on disk is taken as it is.

`--plan` says the same as `install.sh` for each of those rows: a checkout whose `origin` is not the repository asked
for prints `needs manual: <dir> has origin <url>, not <repo>; run git -C <dir> remote set-url origin <repo>, or fix
the repo option` (exit 0, read-only) instead of promising a fast-forward. Whatever spelling of the URL `gh repo
clone` stores (`https://github.com/o/n.git`, `git@github.com:o/n.git`), `same_repo` reads it as the repository
the slug named, so a fresh clone never reads as a mismatch.

## Adopting the profile after a clone

The profile is adopted only when the `dotfiles` module itself ran to the end: a clone that failed, is blocked, waits on a manual step or was skipped may leave a
directory behind, and that is never read as the profile. In those cases the run goes on with the modules only and
ends as before, with the manual step.

## The discovery budget

The calls of one `gh` discovery share a 45 s budget (`DISCOVERY_BUDGET_SECONDS`; a module check is killed at 60 s and runs
the whole discovery inside it: login, listing and up to four `gh repo view` calls would otherwise add to 90 s). A spent
budget ends as a transient `GitHub answered too slowly` manual step, not as "no repository" - and never as a repository
chosen from the names that were asked: when a name that ranks before the match stayed unasked (a long listing, the
budget spent), the answer is the transient manual step too, so a lower-ranked repository is not cached for an hour.
