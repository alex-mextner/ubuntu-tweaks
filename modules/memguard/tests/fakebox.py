"""A fake /proc and /sys/fs/cgroup tree for the sampling tests (port of mem-sentinel's Box).

`Box(tmp)` gives `proc` and `cg` directories; `add_proc` writes the files `memguard_sample`
reads for one pid (`stat`, `statm`, `status`, `smaps_rollup`, `cgroup`), `scope` copies the
cache-heavy fixture cgroup to a relative path under `cg` and `write_procs` fills its
`cgroup.procs`. Memory sizes are bytes; statm is written in the running kernel's page size
so no monkeypatching of os.sysconf is needed.
"""

import os
import shutil

KB = 1024
MB = 1024 ** 2
GB = 1024**3
PAGE = os.sysconf("SC_PAGE_SIZE")
FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "cache-heavy-scope")
TOTAL = 46 * GB


class Box:
    def __init__(self, tmp):
        self.proc = os.path.join(tmp, "proc")
        self.cg = os.path.join(tmp, "cg")
        os.makedirs(os.path.join(self.proc, "pressure"))
        os.makedirs(self.cg)
        self.set_psi(0.0)
        self.set_mem(avail=21.6 * GB, swap_free_pct=0.0)

    def add_proc(self, pid, ppid, comm, anon, cache=0, swap=0, uid=1000, cmdline=None):
        d = os.path.join(self.proc, str(pid))
        os.makedirs(d, exist_ok=True)
        shared = int(cache) // PAGE
        resident = int(anon) // PAGE + shared
        files = {
            "stat": f"{pid} ({comm}) S {ppid} {pid} {pid} 0 -1 0\n",
            "statm": f"{resident * 2} {resident} {shared} 1 0 {resident} 0\n",
            "status": (
                f"Name:\t{comm}\nPPid:\t{ppid}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\nVmSwap:\t{int(swap) // KB} kB\n"
            ),
            "smaps_rollup": f"00000000-ffffffff ---p 00000000 00:00 0  [rollup]\nPss:\t{resident * PAGE // KB} kB\n",
            "cgroup": "0::/\n",
            "cmdline": "\0".join(cmdline or [comm]) + "\0",
        }
        for name, text in files.items():
            with open(os.path.join(d, name), "w") as f:
                f.write(text)

    def scope(self, rel_path):
        """A cgroup at `rel_path` under the root with the fixture's memory files, empty."""
        path = os.path.join(self.cg, rel_path)
        shutil.copytree(FIXTURE, path)
        with open(os.path.join(path, "cgroup.freeze"), "w") as f:
            f.write("0\n")
        self.write_procs(path, [])
        return path

    def write_procs(self, scope, pids):
        with open(os.path.join(scope, "cgroup.procs"), "w") as f:
            f.write("".join(f"{p}\n" for p in pids))
        rel = os.path.relpath(scope, self.cg)
        for pid in pids:
            with open(os.path.join(self.proc, str(pid), "cgroup"), "w") as f:
                f.write(f"0::/{rel}\n")

    def set_mem(self, avail, swap_free_pct=100.0, swap_total=16 * GB):
        free = int(swap_total * swap_free_pct / 100)
        with open(os.path.join(self.proc, "meminfo"), "w") as f:
            f.write(
                f"MemTotal: {TOTAL // KB} kB\nMemFree: {int(avail) // KB} kB\n"
                f"MemAvailable: {int(avail) // KB} kB\n"
                f"SwapTotal: {int(swap_total) // KB} kB\nSwapFree: {free // KB} kB\n"
            )

    def set_anon(self, scope, anon):
        path = os.path.join(scope, "memory.stat")
        with open(path) as f:
            lines = f.read().splitlines()
        lines = [f"anon {int(anon)}" if line.startswith("anon ") else line for line in lines]
        with open(path, "w") as f:
            f.write("\n".join(lines) + "\n")

    def set_swap(self, scope, swap):
        with open(os.path.join(scope, "memory.swap.current"), "w") as f:
            f.write(f"{int(swap)}\n")

    def set_psi(self, full):
        with open(os.path.join(self.proc, "pressure", "memory"), "w") as f:
            f.write(
                f"some avg10={full:.2f} avg60=0.00 avg300=0.00 total=1\n"
                f"full avg10={full:.2f} avg60=0.00 avg300=0.00 total=1\n"
            )
