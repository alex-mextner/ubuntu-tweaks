# Spec: macOS-style dock

Source of truth for the dock tweak. Every user request is recorded verbatim under
*Requests*; *Requirements* is what they mean for the implementation. Change this file
in the same commit as any behavior change.

## Requests (verbatim, in order)

1. «а можешь сделать док на убунту тут как на маке максимально? мб найдешь чтото готовое?»
2. «док на ubuntu работает полностью как на маке но опенсорсный и гибкий. по умолчанию есть папки загрузки и скриншоты справа.»
3. «экспереминтеруй, сравнивай, делай скриншоты и скринкасты, найди маковские референсы, в идеале сделай самую соверменную версию с жидким стеклом»
4. «убедись что стекло будет оптимально реализовано и будет полностью отрисовываться на гпу без затраты больших ресурсов. все что я пишу фиксируй в задачах»
5. «и спеках»
6. «Публичный надо!» (Telegram, about this repo) — `ubuntu-tweaks` is public on GitHub.

## Requirements

### Base and openness
- Built on an existing open-source dock: **Dash2Dock Animated** (GPL-3.0), chosen after a
  side-by-side comparison on GNOME Shell 50.1 (see *Decisions*). Changes live in the fork
  `alex-mextner/dash2dock-lite`, branch `mac-tahoe`, vendored here as a git submodule and
  written so they can go upstream.
- Flexible: every behavior below is a setting in the extension's preferences; the macOS
  look is only the preset in `dconf/dock.ini`.
- Replaces Ubuntu Dock (`ubuntu-dock@ubuntu.com` is disabled by `install.sh`).

### macOS 26 (Tahoe) behavior
- Bottom, centered, floating a few px above the screen edge, not full width.
- Order: apps (Apps grid icon first, then favorites) | separator | running non-favorite
  apps | separator | folder stacks | Trash last.
- Icon magnification on hover, bounce on launch, running-app dots, labels on hover.
- Minimize with the genie effect into the app's icon (Compiz-alike Magic Lamp).
- Clicking the focused app's icon does not minimize it (setting; upstream default kept).

### Folder stacks
- Downloads and Screenshots stacks on the right by default, left of Trash.
- Screenshots = `<XDG Pictures>/<localized "Screenshots">`, where GNOME saves them.
- Any folder can be a stack: setting `folder-stacks` (JSON array of `"path"` or
  `{"path", "title", "icon"}`), editable in Preferences → Others → Folder Stacks.
- A stack opens as a fan of the newest files (hidden files excluded); images show a
  scaled preview (freedesktop thumbnail if present). Folders update live.
- "More…"/the stack's own app open the folder itself.

### Liquid Glass platter
- macOS 26 *Clear* glass: blur of what is behind the dock, edge refraction with slight
  colour fringing, bright 1 px top rim, fainter bottom rim, rounded rectangle
  (radius ≈ 0.25 × platter height), soft drop shadow, light tint from `background-color`.
- Backdrop: wallpaper (default) or live windows (`glass-backdrop`). The dock reserves
  screen space, so windows rarely sit under it and the wallpaper backdrop looks right.
- Rendered entirely on the GPU: Clutter clones + `Shell.BlurEffect` (ACTOR mode) + one
  GLSL pass. No CPU pixel readbacks, no per-frame JS allocation or actor rebuilds;
  geometry/uniforms are pushed only when they change; nothing renders while the dock is
  hidden.
- Measured gnome-shell CPU (headless 1920×1080, 10 s): idle 0.2–0.3 % in every mode;
  with a 30 fps video under the dock 4.1 % glass off, 4.4 % wallpaper backdrop, 6.8 %
  live-windows backdrop — hence wallpaper is the default.

### Evidence
- Reference images of the Tahoe dock, side-by-side screenshots of candidates, and
  screenshots + a screencast of the result (`docs/dock/`), produced in an isolated
  headless GNOME Shell. The genie minimize is checked structurally (the Magic Lamp
  effect attaches to the minimizing window); the headless screencast does not show it.

## Decisions

| Candidate (GNOME 50) | Result in headless GNOME Shell 50.1 |
|---|---|
| Dash2Dock Animated | Works: magnification, bounce, Downloads stack, Trash; 845k installs, active upstream |
| MacOS Dock (vinnytherobot) | Dock never appears: `magnification.js:98` touches a disposed `St.BoxLayout` |
| Ubuntu Dock + Magnific Launcher | Left panel only; no stacks or glass |
| Cupertino Dock Lite | Theming layer for Dash to Dock, no magnification |

- Glass inside the dock uses ACTOR-mode blur on its own backdrop: BACKGROUND-mode blur
  draws nothing inside the dock's offscreen-redirected actor and has square corners on
  GNOME 50; a clone of `global.window_group` is 0×0, so its children are cloned instead.
