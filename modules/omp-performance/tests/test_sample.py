import gzip
import importlib.machinery
import importlib.util
import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1]
loader = importlib.machinery.SourceFileLoader("omp_sample", str(MODULE / "omp-performance-sample"))
spec = importlib.util.spec_from_loader(loader.name, loader)
sample = importlib.util.module_from_spec(spec)
loader.exec_module(sample)


class SampleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def put(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def test_pressure_and_counter_parsers_preserve_units(self):
        path = self.put("pressure", "some avg10=12.50 avg60=3.00 avg300=1.00 total=100000\n")
        self.assertEqual(sample.pressure(path)["some"]["avg10"], 12.5)
        self.assertEqual(sample.pressure(path)["some"]["total"], 100000)
        self.assertEqual(
            sample.counters(self.put("vmstat", "pswpin 123\npswpout 456\n")), {"pswpin": 123, "pswpout": 456}
        )

    def test_missing_sources_are_null_not_zero(self):
        self.assertIsNone(sample.pressure(self.root / "missing"))
        self.assertIsNone(sample.number(self.root / "missing"))
        self.assertIsNone(sample.cgroup(self.root / "missing"))

    def test_scope_reads_real_cgroup_counters_without_command_arguments(self):
        base = "omp.slice/omp-42.scope/"
        self.put(base + "memory.current", "1024\n")
        self.put(base + "memory.swap.current", "4096\n")
        self.put(base + "cpu.stat", "usage_usec 200\n")
        self.put(base + "pids.current", "3\n")
        self.put(base + "memory.events", "oom_kill 1\n")
        self.put(base + "memory.stat", "anon 800\nfile 224\n")
        self.put(base + "cgroup.procs", "42\n")
        self.put("proc/42/comm", "omp\n")
        self.put("proc/42/status", "VmRSS:\t20 kB\nVmSwap:\t3 kB\n")
        self.put("proc/42/cmdline", "secret prompt text")
        measured = sample.scope_stats(self.root / "omp.slice", self.root / "proc")
        self.assertEqual(measured["scopes"][0]["memory_current_bytes"], 1024)
        self.assertEqual(
            measured["scopes"][0]["processes"][0], {"comm": "omp", "count": 1, "rss_kib": 20, "swap_kib": 3}
        )
        self.assertNotIn("secret prompt", json.dumps(measured))

    def test_report_counts_only_valid_intervals_and_handles_reboot(self):
        def rec(boot, t, swap):
            return {
                "utc": f"2026-12-30T00:00:{int(t) % 60:02d}+00:00",
                "boot_id": boot,
                "monotonic_seconds": t,
                "page_size_bytes": 4096,
                "vmstat": {"pswpin": swap, "pswpout": 0},
                "cpu_ticks": [t, 0, 0, t, 0, 0, 0, 0],
                "omp": {"scope_count": 2, "scopes": [], "summary": {"memory_current_bytes": 1024}},
            }

        data = sample.summarize([rec("one", 0, 10), rec("one", 30, 310), rec("two", 0, 0)])
        self.assertEqual(data["valid_intervals"], 1)
        self.assertEqual(data["metrics"]["swap_in_mib_s"]["peak"], 0.0390625)
        self.assertEqual(data["metrics"]["cpu_busy_pct"]["p50"], 50.0)
        self.assertEqual(data["metrics"]["omp_scope_count"]["peak"], 2)

    def test_retention_and_daily_cap(self):
        today = date(2026, 12, 30)
        folder = self.root / "metrics"
        folder.mkdir()
        folder.chmod(0o700)
        stale = folder / f"{today - timedelta(days=9)}.jsonl.gz"
        stale.write_text("old")
        unrelated = folder / "keep.txt"
        unrelated.write_text("keep")
        self.assertTrue(sample.persist(folder, today, {"metric": 1}, max_bytes=52))
        self.assertFalse(stale.exists())
        self.assertTrue(unrelated.exists())
        self.assertFalse(sample.persist(folder, today, {"metric": "x" * 100}, max_bytes=52))
        lines = gzip.decompress((folder / f"{today}.jsonl.gz").read_bytes()).decode().splitlines()
        self.assertEqual([json.loads(line) for line in lines], [{"metric": 1}])


if __name__ == "__main__":
    unittest.main()
