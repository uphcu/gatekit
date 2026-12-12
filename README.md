# gatekit

Static structural graph analyzer and runtime flip-flop force instrumenter for flat gate-level Verilog netlists — built for fast hardware reverse engineering and register-level fault injection.

## Why `gatekit`?

When reverse engineering a flattened standard-cell Verilog netlist with tens of thousands of gates and thousands of flip-flops, rebuilding a simulator per candidate flop or blindly poking every register wastes hours.

`gatekit` splits the problem into two fast stages:
1. **Structural narrowing (`netlist.py`):** Computes backward/forward cones and **bitset-vectorized depth-limited D-input FF support** (`ff_support_counts`) to isolate stepped carry/ripple-counter chains (`support = 0, 1, 2, 3, …`) in seconds — verified on a 119k-line netlist with 33,000 gates and 6,335 flip-flops.
2. **One-build runtime scanning (`instrument` + `ffscan.py`):** Rewrites every FF's `.D(...)` pin behind a runtime-controlled `MUX2` bus (`force_mask[N-1:0]`, `force_val`) and emits a `<out>.map.json` index map. You compile the simulator **once**, then sweep thousands of flops in parallel with incremental, fsync-safe resumable CSV logging and automatic baseline diffing.

## Quick Start

Zero external dependencies (Python 3.10+ stdlib only).

```bash
# Inspect the bundled synthetic 4-bit counter netlist
python3 netlist.py examples/sample_counter.v stats
python3 netlist.py examples/sample_counter.v cone --net done
python3 netlist.py examples/sample_counter.v counter --net done --json

# Statically force a specific flip-flop to constant 1
python3 netlist.py examples/sample_counter.v force --ff ff_cnt3 --value 1 --out /tmp/forced.v

# Instrument all flip-flops with runtime force muxes + JSON index map
python3 netlist.py examples/sample_counter.v instrument --out /tmp/sample_inst.v

# Run unit & end-to-end tests
python3 -m unittest discover -s tests -v
```

### Example `counter --json` Output

```json
{
  "ff_count": 4,
  "support_histogram": {"0": 1, "1": 1, "2": 1, "3": 1},
  "candidates": [
    {"support": 1, "ffs": ["ff_cnt1"]},
    {"support": 2, "ffs": ["ff_cnt2"]},
    {"support": 3, "ffs": ["ff_cnt3"]}
  ]
}
```

### Parallel Resumable Flop Sweep (`ffscan.py`)

Once your instrumented netlist is compiled into a simulator binary (e.g., Verilator / Icarus / VVP) accepting `+forcebit=<idx>`, `+forceval=0|1`, and `+maxcycles=<N>`:

```bash
python3 ffscan.py \
  --build-dir ./build \
  --sim ./obj_dir/simv \
  --cycles 5000 \
  --jobs 8 \
  --csv scan_results.csv
```

- Records the unforced baseline at `flop_index = -1` and verifies SHA-256 of the simulator binary, cycle limit, plusargs, and baseline output before resuming.
- Streams only rows whose output differs from the baseline to `stdout` while durably flushing every completed flop to `--csv`.

## License

MIT
