"""Unit and CLI integration tests for gatekit (netlist.py + ffscan.py)."""
from __future__ import annotations

import csv
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "examples" / "sample_counter.v"
sys.path.insert(0, str(ROOT))

from netlist import Netlist  # noqa: E402


class NetlistTests(unittest.TestCase):
    def setUp(self):
        self.nl = Netlist(str(SAMPLE))

    def test_parse_counts(self):
        self.assertEqual(len(self.nl.ffs), 4)
        self.assertEqual(len(self.nl.gates), 9)
        self.assertEqual(self.nl.resolve("done"), "n_done")

    def test_backward_and_forward_cones(self):
        gates, ffs, _ = self.nl.backward("done")
        self.assertEqual(ffs, {"ff_cnt0", "ff_cnt1", "ff_cnt2", "ff_cnt3"})
        self.assertEqual(len(gates), 3)

        fgates, fffs, _ = self.nl.forward("q0")
        self.assertIn("ff_cnt1", fffs)
        self.assertIn("ff_cnt2", fffs)
        self.assertIn("ff_cnt3", fffs)
        self.assertGreaterEqual(len(fgates), 5)

    def test_stepped_support_matches_batch_bitmap(self):
        single = {name: len(self.nl.ff_support(name)) for name in self.nl.ffs}
        batched = self.nl.ff_support_counts(self.nl.ffs.keys())
        self.assertEqual(single, batched)
        self.assertEqual(batched, {"ff_cnt0": 0, "ff_cnt1": 1, "ff_cnt2": 2, "ff_cnt3": 3})

    def test_cli_counter_json(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "netlist.py"), str(SAMPLE), "counter", "--net", "done", "--json"],
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(proc.stdout)
        self.assertEqual(data["ff_count"], 4)
        supports = [(c["support"], c["ffs"]) for c in data["candidates"]]
        self.assertEqual(supports, [(1, ["ff_cnt1"]), (2, ["ff_cnt2"]), (3, ["ff_cnt3"])])

    def test_force_and_instrument(self):
        with tempfile.TemporaryDirectory() as tmp:
            forced = Path(tmp) / "forced.v"
            subprocess.run(
                [sys.executable, str(ROOT / "netlist.py"), str(SAMPLE), "force",
                 "--ff", "ff_cnt3", "--value", "1", "--out", str(forced)],
                check=True,
                capture_output=True,
                text=True,
            )
            txt = forced.read_text()
            self.assertIn("assign q3 = 1'b1;", txt)
            self.assertNotIn("NS18_DFFR ff_cnt3", txt)

            inst = Path(tmp) / "inst.v"
            subprocess.run(
                [sys.executable, str(ROOT / "netlist.py"), str(SAMPLE), "instrument", "--out", str(inst)],
                check=True,
                capture_output=True,
                text=True,
            )
            inst_txt = inst.read_text()
            self.assertIn("input wire [3:0] force_mask, input wire force_val", inst_txt)
            self.assertEqual(inst_txt.count("NS18_MUX2"), 4)
            mapping = json.loads(Path(str(inst) + ".map.json").read_text())
            self.assertEqual(mapping, {"ff_cnt0": 0, "ff_cnt1": 1, "ff_cnt2": 2, "ff_cnt3": 3})


class FfscanTests(unittest.TestCase):
    def test_parallel_scan_and_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            build = Path(tmp)
            sim = build / "mock_sim"
            sim.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "bit = None\n"
                "for a in sys.argv[1:]:\n"
                "    if a.startswith('+forcebit='):\n"
                "        bit = int(a.split('=', 1)[1])\n"
                "if bit == 2:\n"
                "    print('remaining iterations: 0')\n"
                "else:\n"
                "    print('remaining iterations: 1000')\n"
            )
            sim.chmod(sim.stat().st_mode | stat.S_IXUSR)
            (build / "sample.map.json").write_text(
                json.dumps({"ff_cnt0": 0, "ff_cnt1": 1, "ff_cnt2": 2, "ff_cnt3": 3})
            )
            csv_path = build / "scan.csv"

            # First partial run (--limit 2)
            proc1 = subprocess.run(
                [sys.executable, str(ROOT / "ffscan.py"),
                 "--build-dir", str(build), "--sim", str(sim),
                 "--cycles", "100", "--jobs", "2", "--limit", "2", "--csv", str(csv_path)],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("flop_index", proc1.stdout)

            # Resume full run (picks up remaining flops 2 and 3; flop 2 differs from baseline)
            proc2 = subprocess.run(
                [sys.executable, str(ROOT / "ffscan.py"),
                 "--build-dir", str(build), "--sim", str(sim),
                 "--cycles", "100", "--jobs", "2", "--csv", str(csv_path)],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("ff_cnt2", proc2.stdout)
            with csv_path.open(encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(len(rows), 5)  # baseline (-1) + 4 flops


if __name__ == "__main__":
    unittest.main()
