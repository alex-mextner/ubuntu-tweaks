"""Rendering an HTML page to a picture with the system's WebKitGTK, inside a sandbox that sees only ``/usr``.

``capture`` is called by ``webpage.render``. It starts ``python3 -m uthumb.formats.webshot PAGE OUT`` as a child with a
deadline and, when the caller is not already inside libgnome-desktop's bubblewrap sandbox, inside a bubblewrap sandbox of its
own with the same shape (only ``/usr``, a private ``/tmp``, no network, no ``$HOME``): an HTML file is untrusted input and
WebKit is a large parser, so it never runs next to the user's files. The child runs a private ``broadwayd`` (GTK's
in-memory display server, a unix socket in the sandbox's ``/tmp``), a script-less ephemeral ``WebKit2.WebView`` in a GTK
``OffscreenWindow`` and saves the window as a PNG (``get_pixbuf``: ``get_snapshot`` would need ``python3-gi-cairo``, which
Ubuntu does not install by default). WebKit's own sandbox is switched off in the child: nested user namespaces are exactly what
libgnome-desktop's seccomp filter forbids, and the enclosing bubblewrap is the sandbox.

Any failure (no WebKit, no broadwayd, a timeout, a blank page) raises ``Unsupported`` and the caller draws the title card.
"""

from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from ..errors import Unsupported

PAGE_BYTES = (
    2 * 1024 * 1024
)  # bytes of markup handed to WebKit; the rest of a huge page is not what the top of it looks like
VIEWPORT = 960  # CSS pixels the page is laid out in (square: the thumbnail is square)
DEADLINE = 12.0  # seconds for the whole child; Files shows its generic icon until the thumbnail exists
LOAD_DEADLINE = 6  # seconds the child itself waits for the page: with the display's 2 s and the paint, inside DEADLINE
SETTLE_MILLISECONDS = 250  # after "load finished": styles and images are painted a frame later
DISPLAY = 3  # broadwayd ``:3`` listens on ``broadway4.socket``
TYPELIB_PATTERN = (
    "*/girepository-1.0/WebKit2-4.1.typelib"  # under /usr/lib: the multiarch directory differs per architecture
)
MEMORY_LIMIT_MB = 768  # WebKit starts shrinking its caches here; the deadline ends a page that still grows
PYTHON = "/usr/bin/python3"
FONT_CONFIG = """<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "fonts.dtd">
<fontconfig><dir>/usr/share/fonts</dir><cachedir>{cache}</cachedir>
<alias><family>sans-serif</family><prefer><family>Ubuntu</family><family>Noto Sans</family><family>DejaVu Sans</family></prefer></alias>
<alias><family>serif</family><prefer><family>Noto Serif</family><family>DejaVu Serif</family></prefer></alias>
<alias><family>monospace</family><prefer><family>Ubuntu Mono</family><family>DejaVu Sans Mono</family></prefer></alias>
</fontconfig>
"""


def available() -> bool:
    return (
        next(Path("/usr/lib").glob(TYPELIB_PATTERN), None) is not None
        and Path("/usr/bin/broadwayd").exists()
        and Path("/usr/lib/python3/dist-packages/gi").is_dir()
    )


def in_factory_sandbox() -> bool:
    """libgnome-desktop's sandbox has no ``/home`` and no ``/etc/passwd``; a real session has both."""
    return not Path("/etc/passwd").exists() and not Path("/home").exists()


def package_root() -> str:
    """The directory (or zip) that contains the ``uthumb`` package, for the child's ``PYTHONPATH``."""
    return str(Path(__file__).resolve().parents[2])


def _sandboxed_command(page: str, out_dir: str) -> list[str]:
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise Unsupported("no bubblewrap to run the page renderer in")
    root = package_root()
    if not os.path.isdir(root):
        raise Unsupported("the package is a zip file and no sandbox of its own can be built around it")
    command = [
        bwrap, "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
        "--symlink", "usr/bin", "/bin", "--proc", "/proc", "--dev", "/dev", "--unshare-all", "--die-with-parent",
        "--bind", out_dir, "/tmp/out", "--ro-bind", page, "/tmp/page.html", "--ro-bind", root, "/tmp/uthumb-src",
        "--clearenv", "--setenv", "PATH", "/usr/bin", "--setenv", "PYTHONPATH", "/tmp/uthumb-src",
        PYTHON, "-B", "-m", "uthumb.formats.webshot", "/tmp/page.html", "/tmp/out/page.png",
    ]  # fmt: skip
    for entry in ("/etc/ld.so.cache", "/etc/alternatives"):
        if os.path.exists(entry):
            command[1:1] = ["--ro-bind", entry, entry]
    return command


def capture(page: str) -> str:
    """Render ``page`` and return the path of a PNG the caller owns (in a fresh temporary directory it must remove)."""
    if not available():
        raise Unsupported("WebKitGTK or broadwayd is not installed")
    page = os.path.abspath(
        page
    )  # bubblewrap resolves a relative bind source against the host root, not the caller's directory
    out_dir = tempfile.mkdtemp(prefix="uthumb-web-")
    png = os.path.join(out_dir, "page.png")
    try:
        if in_factory_sandbox():
            command = [PYTHON, "-B", "-m", "uthumb.formats.webshot", page, png]
            environment = {"PATH": "/usr/bin", "PYTHONPATH": package_root()}
        else:
            command = _sandboxed_command(page, out_dir)
            environment = {"PATH": "/usr/bin"}
        child = subprocess.Popen(
            command,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            child.wait(DEADLINE)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)  # the child's broadwayd and WebKit processes go with it
            child.wait()
            raise Unsupported("the page took too long to render") from None
        finally:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if child.returncode != 0 or not os.path.isfile(png):
            raise Unsupported(f"the page renderer failed (exit {child.returncode})")
        return png
    except BaseException:
        shutil.rmtree(out_dir, ignore_errors=True)
        raise


# ---- the child: runs inside the sandbox ----


def _prepare_environment(scratch: str) -> None:
    runtime = os.path.join(scratch, "run")
    os.mkdir(runtime, 0o700)
    cache = os.path.join(scratch, "cache")
    os.mkdir(cache)
    config = os.path.join(scratch, "fonts.conf")
    Path(config).write_text(FONT_CONFIG.format(cache=cache))
    os.environ.update(
        HOME=scratch,
        XDG_RUNTIME_DIR=runtime,
        XDG_CACHE_HOME=cache,
        XDG_CONFIG_HOME=scratch,
        XDG_DATA_HOME=scratch,
        FONTCONFIG_FILE=config,
        GDK_BACKEND="broadway",
        BROADWAY_DISPLAY=f":{DISPLAY}",
        NO_AT_BRIDGE="1",
        GSETTINGS_BACKEND="memory",
        GIO_USE_VFS="local",
        WEBKIT_DISABLE_COMPOSITING_MODE="1",
        WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS="1",
        LC_ALL="C.UTF-8",
    )


def _start_display(runtime: str) -> subprocess.Popen:
    server = subprocess.Popen(
        ["/usr/bin/broadwayd", f":{DISPLAY}"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    # broadwayd listens in the abstract socket namespace: the name only looks like a file in the runtime directory
    address = "\0" + os.path.join(runtime, f"broadway{DISPLAY + 1}.socket")
    for _ in range(40):
        probe = socket.socket(socket.AF_UNIX)
        try:
            probe.connect(address)
            return server
        except OSError:
            pass
        finally:
            probe.close()
        if server.poll() is not None:
            break
        time.sleep(0.05)
    server.kill()
    raise Unsupported("broadwayd did not start")


def _shoot(page: str, png: str) -> None:
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("WebKit2", "4.1")
    from gi.repository import GLib, Gtk, WebKit2

    if not Gtk.init_check()[0]:
        raise Unsupported("GTK found no display")
    # Broadway has no settings daemon: ``gtk-xft-dpi`` stays -1 and WebKit derives a negative device scale from it, so the page
    # lays out at a hundredth of its size and draws only its text
    Gtk.Settings.get_default().set_property("gtk-xft-dpi", 96 * 1024)
    with open(page, "rb") as handle:
        markup = handle.read(PAGE_BYTES)
    pressure = WebKit2.MemoryPressureSettings.new()
    pressure.set_memory_limit(MEMORY_LIMIT_MB)
    WebKit2.WebsiteDataManager.set_memory_pressure_settings(pressure)  # before the first web process starts
    context = WebKit2.WebContext.new_ephemeral()
    view = WebKit2.WebView.new_with_context(context)
    settings = view.get_settings()
    settings.set_enable_javascript(False)
    settings.set_enable_media(False)
    settings.set_enable_webgl(False)
    settings.set_enable_html5_local_storage(False)
    settings.set_enable_html5_database(False)
    settings.set_enable_dns_prefetching(False)
    window = Gtk.OffscreenWindow()
    window.set_default_size(VIEWPORT, VIEWPORT)
    window.add(view)
    view.set_size_request(VIEWPORT, VIEWPORT)
    window.show_all()
    loop = GLib.MainLoop()
    outcome = {"ok": False}

    def save() -> bool:
        window.get_pixbuf().savev(png, "png", [], [])
        outcome["ok"] = True
        loop.quit()
        return False

    def changed(_view, event) -> None:
        if event == WebKit2.LoadEvent.FINISHED:
            GLib.timeout_add(SETTLE_MILLISECONDS, save)

    view.connect("load-changed", changed)
    view.connect("load-failed", lambda *_: (loop.quit(), True)[1])
    view.connect("web-process-terminated", lambda *_: loop.quit())
    GLib.timeout_add_seconds(LOAD_DEADLINE, loop.quit)
    view.load_bytes(GLib.Bytes.new(markup), "text/html", None, None)
    loop.run()
    if not outcome["ok"]:
        raise Unsupported("the page did not finish loading")


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        sys.stderr.write("usage: python3 -m uthumb.formats.webshot PAGE OUT.png\n")
        return 2
    # inside the parent's output directory, which the parent removes even when this child is killed before its own cleanup
    scratch = tempfile.mkdtemp(prefix="uthumb-gtk-", dir=os.path.dirname(os.path.abspath(argv[2])))
    code = 1
    server = None
    try:
        _prepare_environment(scratch)
        server = _start_display(os.environ["XDG_RUNTIME_DIR"])
        _shoot(argv[1], argv[2])
        code = 0
    except (
        Exception
    ) as error:  # the parent only needs to know it failed; the reason goes to stderr for a human running it by hand
        sys.stderr.write(f"webshot: {type(error).__name__}: {error}\n")
    finally:
        sys.stderr.flush()
        if server is not None:
            server.terminate()
        shutil.rmtree(scratch, ignore_errors=True)
        os._exit(code)  # WebKit's shutdown can hang; the sandbox or the parent's process-group kill ends its helpers


if __name__ == "__main__":
    sys.exit(main(sys.argv))
