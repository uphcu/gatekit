#!/usr/bin/env python3
"""Scan runtime-instrumented FFs without rebuilding the simulator.

The testbench must accept +forcebit=<global index>, +forceval=0|1 and
+maxcycles=N. No +forcebit means an all-zero mask (the baseline).
Use --limit 20 for a smoke scan; subset maps retain their original indices.
CSV index -1 records the unforced baseline. Resume requires the same simulator,
cycle count, extra plusargs, force value, mapping, and baseline output.
"""

import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait


FIELDS = ["flop_index", "flop_name", "force_value", "printed_line", "wall_seconds",
          "cycles", "sim_sha256", "sim_args"]


def positive(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def load_mapping(build, filename):
    if filename:
        path = Path(filename).expanduser().resolve()
    else:
        paths = sorted(build.glob("*.map.json"))
        if len(paths) != 1:
            raise ValueError("specify --flops-from (expected exactly one *.map.json in build dir)")
        path = paths[0]
    mapping = json.loads(path.read_text())
    if not isinstance(mapping, dict) or not mapping:
        raise ValueError("flop map must be a nonempty JSON object: {instance_name: index}")
    if any(not isinstance(name, str) or not name or type(idx) is not int or idx < 0
           for name, idx in mapping.items()):
        raise ValueError("flop map requires nonempty names and nonnegative integer indices")
    if len(set(mapping.values())) != len(mapping):
        raise ValueError("flop map contains duplicate indices")
    return {idx: name for name, idx in mapping.items()}


class Simulator:
    def __init__(self, binary, build, cycles, value, extra, timeout, banner_regex=r"remaining iterations"):
        self.command = [str(binary), f"+maxcycles={cycles}", f"+forceval={value}", *extra]
        self.build, self.timeout = build, timeout
        self.banner_re = re.compile(banner_regex)
        self.lock = threading.Lock()
        self.active = set()
        self.stopped = False

    def run(self, index=None):
        command = self.command + ([] if index is None else [f"+forcebit={index}"])
        start = time.perf_counter()
        with self.lock:
            if self.stopped:
                raise RuntimeError("scan stopped")
            process = subprocess.Popen(command, cwd=self.build, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE)
            self.active.add(process)
        try:
            try:
                stdout, stderr = process.communicate(timeout=self.timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                raise RuntimeError(f"simulator timed out for index {index}") from None
            elapsed = time.perf_counter() - start
            if process.returncode:
                detail = (stderr + stdout).decode("utf-8", errors="replace")[-2000:]
                raise RuntimeError(f"simulator exited {process.returncode} for index {index}: {detail}")
            lines = [line.strip() for line in stdout.decode("utf-8", errors="replace").splitlines()
                     if self.banner_re.search(line)]
            return "\n".join(lines) if lines else "no banner", elapsed
        finally:
            with self.lock:
                self.active.discard(process)

    def stop(self):
        with self.lock:
            self.stopped = True
            for process in self.active:
                if process.poll() is None:
                    process.kill()


def scan(args):
    build = Path(args.build_dir).expanduser().resolve()
    binary = Path(args.sim).expanduser()
    if not binary.is_absolute():
        binary = build / binary
    binary = binary.resolve(strict=True)
    if not os.access(binary, os.X_OK):
        raise ValueError(f"simulator is not executable: {binary}")
    mapping = load_mapping(build, args.flops_from)
    if args.start < 0:
        raise ValueError("--start must be nonnegative")
    for arg in args.sim_arg:
        if not arg.startswith("+") or re.match(r"\+(forcebit|forceval|maxcycles)(=|$)", arg):
            raise ValueError("--sim-arg must be a plusarg other than forcebit, forceval, maxcycles")
    config = {"force_value": str(args.value), "cycles": str(args.cycles),
              "sim_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
              "sim_args": json.dumps(args.sim_arg)}
    csv_path = Path(args.csv).expanduser()
    existing = {}
    if csv_path.exists() and csv_path.stat().st_size:
        with csv_path.open(newline="", encoding="utf-8") as stream:
            reader = csv.DictReader(stream)
            if reader.fieldnames != FIELDS:
                raise ValueError(f"incompatible CSV header in {csv_path}")
            for row in reader:
                if None in row or any(value is None for value in row.values()):
                    raise ValueError("incomplete CSV row; remove its final partial line before resuming")
                index = int(row["flop_index"])
                if index in existing:
                    raise ValueError(f"duplicate CSV index {index}")
                if any(row[key] != value for key, value in config.items()):
                    raise ValueError("CSV configuration differs; use another --csv for this scan")
                if index != -1 and mapping.get(index) != row["flop_name"]:
                    raise ValueError(f"CSV index/name does not match supplied mapping: {index}")
                float(row["wall_seconds"])
                existing[index] = row
        if -1 not in existing:
            raise ValueError("CSV is missing its baseline row")

    simulator = Simulator(binary, build, args.cycles, args.value, args.sim_arg, args.timeout,
                          banner_regex=args.banner_regex)
    executor = None
    started = time.perf_counter()
    try:
        baseline, baseline_time = simulator.run()
        if -1 in existing and existing[-1]["printed_line"] != baseline:
            raise ValueError("baseline output changed; use another --csv")
        print(f"Baseline ({baseline_time:.6f}s): {baseline}", file=sys.stderr, flush=True)
        if baseline == "no banner":
            print("Baseline has no banner at this cycle limit; only appearance of a banner can differ.",
                  file=sys.stderr)
        selected = [idx for idx in sorted(mapping) if idx >= args.start]
        if args.limit is not None:
            selected = selected[:args.limit]
        pending = iter(idx for idx in selected if idx not in existing)
        completed, differences, run_times = 0, 0, []
        display = csv.DictWriter(sys.stdout, fieldnames=FIELDS)
        display.writeheader()

        def show_difference(row):
            if row["printed_line"] != baseline:
                display.writerow(row)
                sys.stdout.flush()
                return 1
            return 0

        for idx in selected:
            if idx in existing:
                differences += show_difference(existing[idx])
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        with csv_path.open("a", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=FIELDS)

            def save(index, name, line, elapsed):
                row = dict(config, flop_index=index, flop_name=name,
                           printed_line=line, wall_seconds=f"{elapsed:.6f}")
                writer.writerow(row)
                stream.flush()
                os.fsync(stream.fileno())
                return row

            if not existing:
                writer.writeheader()
                save(-1, "(baseline)", baseline, baseline_time)
            executor = ThreadPoolExecutor(max_workers=args.jobs)
            futures = {}

            def submit_next():
                index = next(pending, None)
                if index is not None:
                    futures[executor.submit(simulator.run, index)] = index

            for _ in range(args.jobs):
                submit_next()
            while futures:
                done, _ = wait(futures, return_when=FIRST_COMPLETED)
                for future in done:
                    index = futures.pop(future)
                    line, elapsed = future.result()
                    row = save(index, mapping[index], line, elapsed)
                    completed += 1
                    run_times.append(elapsed)
                    differences += show_difference(row)
                    submit_next()
        elapsed = time.perf_counter() - started
        print(f"Completed: {completed} new, {len(selected)-completed} resumed; "
              f"{differences}/{len(selected)} differ; elapsed {elapsed:.6f}s; CSV {csv_path}",
              file=sys.stderr)
        if run_times:
            mean = sum(run_times) / len(run_times)
            print(f"Mean candidate wall time: {mean:.6f}s; "
                  f"estimated {len(mapping)}-flop scan at jobs={args.jobs}: "
                  f"{mean * len(mapping) / args.jobs:.3f}s (excludes baseline)", file=sys.stderr)
    finally:
        simulator.stop()
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--build-dir", required=True)
    parser.add_argument("--sim", default="./obj_dir/simv", help="absolute or relative to --build-dir")
    parser.add_argument("--cycles", type=positive, default=5000)
    parser.add_argument("--jobs", type=positive, default=4)
    parser.add_argument("--flops-from", help="name-to-index JSON; otherwise discover in build dir")
    parser.add_argument("--csv", default="out.csv", help="incremental/resumable CSV path")
    parser.add_argument("--value", type=int, choices=(0, 1), default=0)
    parser.add_argument("--start", type=int, default=0, help="first global index (inclusive)")
    parser.add_argument("--limit", type=positive, help="maximum number of selected flops, including resumed rows")
    parser.add_argument("--timeout", type=positive, default=60, help="per-run timeout in seconds")
    parser.add_argument("--sim-arg", action="append", default=[], help="extra plusarg, e.g. --sim-arg=+status=1000")
    parser.add_argument("--banner-regex", default=r"remaining iterations",
                        help="regex selecting status/banner lines from simulator stdout")
    args = parser.parse_args()
    try:
        scan(args)
    except KeyboardInterrupt:
        print("Scan interrupted; completed CSV rows are saved. Rerun the same command to resume.", file=sys.stderr)
        return 130
    except (OSError, ValueError, RuntimeError, csv.Error) as error:
        print(f"ffscan: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
