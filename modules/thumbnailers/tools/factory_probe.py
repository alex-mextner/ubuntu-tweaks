#!/usr/bin/python3 -B
"""factory_probe.py OUTDIR FILE...: thumbnail files through libgnome-desktop's real factory, one JSON line per file.

This is what Files, the file chooser and the dock's cache fill do: ask GIO for the MIME type, ask the thumbnail factory
whether a thumbnailer is registered for it, and let the factory run that thumbnailer inside its bubblewrap sandbox.
Nothing here knows ``uthumb``; whichever ``.thumbnailer`` entry the search path (``XDG_DATA_HOME``, ``XDG_DATA_DIRS``)
offers is the one that runs. The picture goes to ``OUTDIR/<name>.png``. Run it with a scratch ``HOME``, ``XDG_DATA_HOME``
and ``XDG_CACHE_HOME`` so the real thumbnail cache is never touched (the factory itself writes no cache entry here: only
``generate_thumbnail`` is called).

Needs the system python3 (python3-gi, gir1.2-gnomedesktop-4.0). Exit 0 when every file got a picture, 1 otherwise.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import gi

gi.require_version("GnomeDesktop", "4.0")
from gi.repository import Gio, GnomeDesktop  # noqa: E402

SIZE = GnomeDesktop.DesktopThumbnailSize.LARGE


def probe(factory: GnomeDesktop.DesktopThumbnailFactory, path: Path, outdir: Path) -> dict[str, object]:
    gfile = Gio.File.new_for_path(str(path))
    info = gfile.query_info("standard::content-type,time::modified", Gio.FileQueryInfoFlags.NONE, None)
    mime = info.get_content_type() or ""
    uri = gfile.get_uri()
    mtime = info.get_attribute_uint64("time::modified")
    result: dict[str, object] = {"file": path.name, "mime": mime, "can_thumbnail": False, "ok": False}
    if not factory.can_thumbnail(uri, mime, mtime):
        result["error"] = "no thumbnailer registered for this MIME type"
        return result
    result["can_thumbnail"] = True
    try:
        pixbuf = factory.generate_thumbnail(uri, mime, None)
    except Exception as error:  # GLib.Error: the thumbnailer ran and failed, or the sandbox could not start
        result["error"] = str(error)
        return result
    if pixbuf is None:
        result["error"] = "the thumbnailer produced no picture"
        return result
    pixbuf.savev(str(outdir / f"{path.name}.png"), "png", [], [])
    result.update(ok=True, width=pixbuf.get_width(), height=pixbuf.get_height())
    return result


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        sys.stderr.write("usage: factory_probe.py OUTDIR FILE...\n")
        return 2
    outdir = Path(argv[1])
    outdir.mkdir(parents=True, exist_ok=True)
    factory = GnomeDesktop.DesktopThumbnailFactory.new(SIZE)
    failed = False
    for name in argv[2:]:
        result = probe(factory, Path(name), outdir)
        failed = failed or not result["ok"]
        print(json.dumps(result), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
