#!/usr/bin/env python3
"""netlist.py — Static graph analyzer and flip-flop force instrumenter for flat gate-level Verilog netlists.

In gate-level hardware reverse engineering, blindly probing thousands of flip-flops
is prohibitively slow until candidate state/counter registers are narrowed down.
`netlist.py` analyzes the structural graph directly (backward/forward cones,
bitset-vectorized D-input FF support, stepped ripple-counter signatures) and
rewrites netlists for either static constant forcing (`force`) or runtime
per-flop mux injection (`instrument`).

Commands:
  stats                                           : Gate/FF/net totals and cell histogram
  cone --net <net> [--max-gates N] [--through-ff] : Backward fan-in cone to driving FFs
  fwd  --net <net> [--max-gates N]                : Forward fan-out cone to affected FFs
  support --net <net>                             : D-input FF support sizes in cone
  counter --net <net> [--json]                    : Stepped-support counter register candidates
  force --ff ff0,ff1,... [--value 0|1]            : Replace selected FFs with constant assignments
  instrument --out <path.v> [--port-width-name …] : Inject runtime force muxes on every FF D pin

Verified on a 119k-line flat standard-cell netlist (33k gates, 6,335 flip-flops).
"""
import argparse, json, re, sys
from pathlib import Path
from collections import defaultdict, deque

INST_RE = re.compile(r'^\s*(NS18_[A-Z0-9]+)\s+(\w+)\s*\((.*?)\)\s*;', re.S | re.M)
PIN_RE = re.compile(r'\.(\w+)\s*\(\s*([^)\s]+)\s*\)')
DECL_RE = re.compile(r'^\s*(input|output|inout)\s+(?:reg\s+|wire\s+)?([^;]+);')
ASSIGN_RE = re.compile(r'^\s*assign\s+([A-Za-z_]\w*)\s*=\s*([A-Za-z_]\w*)\s*;', re.M)

class Netlist:
    def __init__(self, path):
        self.path = path
        self.nets = set()
        self.ffs = {}          # inst name -> {"type","Q","QN","D","CK","R"}
        self.gates = {}        # inst name -> {"type","pins"}
        self.driver = {}       # net -> (kind, inst, pin)  kind: "ff"|"gate"|"input"
        self.alias = {}        # net -> net  (assign 별칭: assign out = inner_net;)
        self._parse(path)

    def _parse(self, path):
        with open(path, encoding="utf-8", errors="replace") as fh:
            txt = fh.read()
        for m in DECL_RE.finditer(txt):
            for n in m.group(2).split(","):
                self.nets.add(n.strip())
                self.driver[n.strip()] = ("input", None, None)
        for m in INST_RE.finditer(txt):
            typ, name, body = m.group(1), m.group(2), m.group(3)
            pins = {p: n for p, n in PIN_RE.findall(body)}
            for n in pins.values():
                self.nets.add(n)
            if "DFF" in typ:
                entry = {"type": typ, "Q": pins.get("Q"), "QN": pins.get("QN"), "D": pins.get("D"),
                         "CK": pins.get("CK"), "R": pins.get("RN") or pins.get("SN")}
                self.ffs[name] = entry
                for pin in ("Q", "QN"):
                    if entry.get(pin):
                        self.driver[entry[pin]] = ("ff", name, pin)
            else:
                self.gates[name] = {"type": typ, "pins": pins}
                out = pins.get("Y") or pins.get("QN")
                if out:
                    self.driver[out] = ("gate", name, "Y")
        for m in ASSIGN_RE.finditer(txt):
            self.alias[m.group(1)] = m.group(2)

    def resolve(self, net):
        """assign 별칭 체인을 따라 실제 구동 넷을 돌려준다(순환 방지)."""
        seen = set()
        while net in self.alias and net not in seen:
            seen.add(net)
            net = self.alias[net]
        return net

    def drv(self, net):
        return self.driver.get(self.resolve(net))

    # ── 방향 탐색 ──────────────────────────────────────────────────────────────
    def _preds(self, net):
        d = self.drv(net)
        if not d or d[0] != "gate":
            return []
        pins = self.gates[d[1]]["pins"]
        return [v for k, v in pins.items() if k != "Y"]

    def backward(self, net, max_gates=2_000_000, through_ff=False):
        """through_ff=True 면 FF 를 통과해 그 D 입력 콘까지 거슬러 올라간다(구조 분석용)."""
        seen_g, ffs, nets = set(), set(), {net}
        q = deque([net])
        while q:
            cur = q.popleft()
            d = self.drv(cur)
            if not d:
                continue
            kind, inst, pin = d
            if kind == "ff":
                ffs.add(inst)
                if through_ff:
                    dn = self.ffs[inst].get("D")
                    if dn and dn not in nets:
                        nets.add(dn); q.append(dn)
                continue
            if kind != "gate" or inst in seen_g:
                continue
            seen_g.add(inst)
            if len(seen_g) > max_gates:
                break
            for p in self._preds(cur):
                if p not in nets:
                    nets.add(p); q.append(p)
        return seen_g, ffs, nets

    def forward(self, net, max_gates=2_000_000):
        fan = defaultdict(list)                    # net -> [gate inst]
        for inst, g in self.gates.items():
            for k, v in g["pins"].items():
                if k != "Y":
                    fan[v].append(inst)
        seen_g, ffs, nets = set(), set(), {net}
        q = deque([net])
        while q:
            cur = q.popleft()
            for inst in fan.get(cur, []):
                if inst in seen_g:
                    continue
                seen_g.add(inst)
                if len(seen_g) > max_gates:
                    return seen_g, ffs, nets
                y = self.gates[inst]["pins"].get("Y")
                if y:
                    nets.add(y); q.append(y)
            # 이 넷이 FF 의 D 로 들어가면 그 FF 는 '영향받는' 대상
            for name, ff in self.ffs.items():
                if ff.get("D") == cur:
                    ffs.add(name)
        return seen_g, ffs, nets

    def ff_support(self, ff_name, depth=25, cap=4000):
        """FF 의 D 로부터 역방향으로 만나는 다른 FF 들의 집합(깊이 제한)."""
        start = self.ffs[ff_name].get("D")
        if not start:
            return set()
        seen, out = set(), set()
        q = deque([(start, 0)])
        while q:
            net, d0 = q.popleft()
            drv = self.drv(net)
            if not drv:
                continue
            kind, inst, _ = drv
            if kind == "ff":
                if inst != ff_name:
                    out.add(inst)
                continue
            if kind != "gate" or inst in seen or d0 >= depth:
                continue
            seen.add(inst)
            if len(seen) > cap:
                break
            for p in self._preds(net):
                q.append((p, d0 + 1))
        return out

    def ff_support_counts(self, ff_names, depth=25, cap=4000):
        """Batch ff_support cardinalities, sharing depth-limited reachability.

        Low bits identify FFs; high bits identify visited gates so we can detect
        the legacy search cap. Each round reads only the previous round: a gate
        consumes exactly one unit of depth, even in a combinational cycle.
        Only two levels are retained, and aliases/pins are resolved just once.
        """
        ff_names = list(ff_names)
        if not ff_names:
            return {}
        ff_index = {name: i for i, name in enumerate(self.ffs)}
        gate_index = {name: i for i, name in enumerate(self.gates)}
        ff_count = len(ff_index)
        ff_mask = (1 << ff_count) - 1

        def node(net):
            drv = self.drv(net)
            if drv and drv[0] == "gate":
                return gate_index[drv[1]]
            if drv and drv[0] == "ff":
                return ~ff_index[drv[1]]
            return None

        roots = {name: node(self.ffs[name].get("D")) for name in ff_names}
        if depth <= 0:
            return {name: int(root is not None and root < 0
                              and ~root != ff_index[name])
                    for name, root in roots.items()}

        bases, gate_preds, ordered_preds = [], [], []
        for name in gate_index:
            # Match _preds exactly, including pin order for capped searches.
            preds = tuple(p for pin, net in self.gates[name]["pins"].items()
                          if pin != "Y" and (p := node(net)) is not None)
            bits = 0
            for p in preds:
                if p < 0:
                    bits |= 1 << ~p
            bases.append(bits)
            gate_preds.append(tuple(p for p in preds if p >= 0))
            ordered_preds.append(preds)

        previous = [0] * len(gate_index)
        active = list(range(len(gate_index)))
        for _ in range(depth):
            current, changed = previous.copy(), []
            for i in active:
                bits = bases[i] | (1 << (ff_count + i))
                for p in gate_preds[i]:
                    bits |= previous[p]
                if bits != previous[i]:
                    current[i] = bits
                    changed.append(i)
            previous = current
            # Gate tags make a stable bitmap a complete closure: no new gate
            # at this distance means no longer path can discover a new gate/FF.
            active = changed
            if not active:
                break

        def capped_support(root):
            # A cap truncates BFS in pin order, which a set union cannot model.
            # Cache by D-input node (not by FF) and use the compiled graph only
            # for the exceptional roots whose gate bitmap exceeds the cap.
            seen, bits = set(), 0
            queue = deque([(root, 0)])
            while queue:
                p, level = queue.popleft()
                if p < 0:
                    bits |= 1 << ~p
                    continue
                if p in seen or level >= depth:
                    continue
                seen.add(p)
                if len(seen) > cap:
                    break
                queue.extend((q, level + 1) for q in ordered_preds[p])
            return bits

        cached, counts = {}, {}
        for name, root in roots.items():
            if root is None:
                bits = 0
            elif root < 0:
                bits = 1 << ~root
            elif root in cached:
                bits = cached[root]
            else:
                reach = previous[root]
                bits = (capped_support(root) if (reach >> ff_count).bit_count() > cap
                        else reach & ff_mask)
                cached[root] = bits
            counts[name] = (bits & ~(1 << ff_index[name])).bit_count()
        return counts

# ── 명령 ──────────────────────────────────────────────────────────────────────
def cmd_stats(nl, a):
    kinds = defaultdict(int)
    for g in nl.gates.values():
        kinds[g["type"]] += 1
    for f in nl.ffs.values():
        kinds[f["type"]] += 1
    print(f"file    {nl.path}")
    print(f"nets    {len(nl.nets)}")
    print(f"gates   {len(nl.gates)}")
    print(f"ffs     {len(nl.ffs)}  (DFFS {sum(1 for f in nl.ffs.values() if f['type'].endswith('DFFS'))}, "
          f"DFFR {sum(1 for f in nl.ffs.values() if f['type'].endswith('DFFR'))})")
    print("cells:")
    for k, v in sorted(kinds.items(), key=lambda kv: -kv[1]):
        print(f"  {k:14s} {v}")

def cmd_cone(nl, a):
    g, ffs, nets = nl.backward(a.net, a.max_gates, through_ff=getattr(a, 'through_ff', False))
    print(f"backward cone from {a.net}: gates={len(g)} nets={len(nets)} ffs={len(ffs)}")
    for name in sorted(ffs)[:a.show]:
        print(f"  FF {name}  type={nl.ffs[name]['type']}")
    if len(ffs) > a.show:
        print(f"  ... +{len(ffs) - a.show}")

def cmd_fwd(nl, a):
    g, ffs, nets = nl.forward(a.net, a.max_gates)
    print(f"forward from {a.net}: gates={len(g)} nets={len(nets)} ffs_reached={len(ffs)}")
    for name in sorted(ffs)[:a.show]:
        print(f"  FF {name}")

def cmd_support(nl, a):
    _g, ffs, _n = nl.backward(a.net, a.max_gates, through_ff=True)
    print(f"Computing D-input FF support across {len(ffs)} FFs (depth={a.depth})")
    rows = []
    for name in ffs:
        sup = nl.ff_support(name, depth=a.depth)
        rows.append((len(sup), name, nl.ffs[name]["type"]))
    rows.sort(reverse=True)
    print("support  FF            type")
    for n, name, typ in rows[:a.show]:
        print(f"{n:7d}  {name:12s}  {typ}")

def cmd_counter(nl, a):
    """Counter heuristic: stepped support sizes (1, 2, 3, ...) identify ripple/carry chains."""
    _g, ffs, _n = nl.backward(a.net, a.max_gates, through_ff=True)
    by = defaultdict(list)
    for name, n in sorted(nl.ff_support_counts(ffs, depth=a.depth).items()):
        by[n].append(name)
    mono = [(n, names) for n, names in sorted(by.items()) if n >= 1]
    if a.json:
        print(json.dumps({
            "ff_count": len(ffs),
            "support_histogram": {str(n): len(by[n]) for n in sorted(by)},
            "candidates": [{"support": n, "ffs": names}
                           for n, names in mono[:20] if len(names) <= 4],
        }))
        return
    print(f"Analyzed {len(ffs)} FFs, support distribution (first 12 buckets):")
    for n in sorted(by)[:12]:
        print(f"  support={n:<4} count={len(by[n]):<5} e.g.: {', '.join(by[n][:3])}")
    if mono:
        print("\nStepped-support candidates (counter signature: support 1,2,3,... with 1-4 FFs each):")
        for n, names in mono[:20]:
            if len(names) <= 4:
                print(f"  support={n}: {', '.join(names)}")

def cmd_force(nl, a):
    names = [x.strip() for x in a.ff.split(",") if x.strip()]
    missing = [n for n in names if n not in nl.ffs]
    if missing:
        raise SystemExit(f"unknown FF instance(s): {missing[:5]}")
    txt = open(nl.path, encoding="utf-8", errors="replace").read()
    val = a.value
    n_done = 0
    for name in names:
        ff = nl.ffs[name]
        pat = re.compile(r'^\s*' + re.escape(ff["type"]) + r'\s+' + re.escape(name) + r'\s*\(.*?\)\s*;',
                         re.S | re.M)
        m = pat.search(txt)
        if not m:
            print(f"  warning: could not locate instance text for {name}", file=sys.stderr); continue
        q = ff.get("Q") or ff.get("QN")
        repl = f"  assign {q} = 1'b{val};   // forced {name}"
        txt = txt[:m.start()] + repl + txt[m.end():]
        n_done += 1
    out = a.out or nl.path.replace(".v", f"_forced{val}.v")
    open(out, "w").write(txt)
    print(f"forced {n_done}/{len(names)} FFs to {val} → {out}")

def cmd_instrument(nl, a):
    """Route every parsed FF's D through a runtime-selectable NS18 mux."""
    source, out = Path(nl.path), Path(a.out)
    if source.resolve() in (out.resolve(), Path(str(out) + ".map.json").resolve()):
        raise SystemExit("instrument output must not overwrite the source netlist")
    txt = source.read_text(encoding="utf-8")
    # Header handling is separate from instance parsing: INST_RE/PIN_RE and
    # Netlist.ffs remain the single source of truth for the actual rewrite.
    if len(re.findall(r'^\s*module\b', txt, re.M)) != 1:
        raise SystemExit("instrument expects one flattened module per file")
    header = re.search(
        r'\bmodule\s+\w+\s*(?:#\s*\((?:[^()]|\([^()]*\))*\)\s*)?'
        r'\((?P<ports>.*?)\)\s*;', txt, re.S)
    if not header:
        raise SystemExit("unsupported module header (expected a parenthesized port list)")
    mask = a.port_width_name
    if not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9$]*', mask) or mask == "force_val":
        raise SystemExit("--port-width-name must be a distinct Verilog identifier")
    identifiers = set(re.findall(r'[A-Za-z_][A-Za-z_0-9$]*', txt))
    if mask in identifiers or "force_val" in identifiers:
        raise SystemExit("force port name already exists in the netlist")
    mapping = {name: i for i, name in enumerate(sorted(nl.ffs))}
    if not mapping:
        raise SystemExit("no flip-flops found")
    missing = [name for name in mapping if nl.ffs[name]["D"] is None]
    if missing:
        raise SystemExit(f"flip-flops missing a parsed D pin: {missing[:5]}")

    def allocate(base):
        name, suffix = base, 0
        while name in identifiers:
            suffix += 1
            name = f"{base}_{suffix}"
        identifiers.add(name)
        return name

    wires, injected = {}, []
    for name, i in mapping.items():
        wire = wires[name] = allocate(f"_fz_{i}")
        mux = allocate(f"_fmx_{i}")
        injected.append(f"  wire {wire};\n"
                        f"  NS18_MUX2 {mux} ( .A({nl.ffs[name]['D']}), "
                        f".B(force_val), .S({mask}[{i}]), .Y({wire}) );\n")
    replaced = set()

    def rewrite_instance(match):
        name = match.group(2)
        if name not in mapping:
            return match.group(0)
        if name in replaced:
            raise SystemExit(f"duplicate flip-flop instance: {name}")
        body, count = PIN_RE.subn(
            lambda pin: f".D({wires[name]})" if pin.group(1) == "D" else pin.group(0),
            match.group(3))
        if count == 0 or len([p for p, _ in PIN_RE.findall(match.group(3)) if p == "D"]) != 1:
            raise SystemExit(f"expected exactly one D pin on {name}")
        replaced.add(name)
        start = match.start(3) - match.start()
        end = match.end(3) - match.start()
        return match.group(0)[:start] + body + match.group(0)[end:]

    # Replace the header first; instance substitution does not touch port text.
    ports = header.group("ports").rstrip()
    comma = "," if ports.strip() else ""
    ansi = bool(re.search(r'\b(input|output|inout)\b', ports))
    if ansi:
        new_ports = f"{ports}{comma}\n  input wire [{len(mapping)-1}:0] {mask}, input wire force_val\n"
        declarations = ""
    else:
        new_ports = f"{ports}{comma} {mask}, force_val"
        declarations = f"  input [{len(mapping)-1}:0] {mask};\n  input force_val;\n"
    txt = (txt[:header.start("ports")] + new_ports
           + txt[header.end("ports"):header.end()] + "\n" + declarations
           + "".join(injected) + txt[header.end():])
    txt = INST_RE.sub(rewrite_instance, txt)
    if replaced != set(mapping):
        raise SystemExit("not all parsed flip-flops were instrumented")
    out.write_text(txt, encoding="utf-8")
    map_path = Path(str(out) + ".map.json")
    map_path.write_text(json.dumps(mapping, indent=2) + "\n", encoding="utf-8")
    print(f"instrumented {len(mapping)} flip-flops → {out}")
    print(f"flop mapping: {map_path}", file=sys.stderr)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("file")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("stats")
    for name in ("cone", "fwd", "support", "counter"):
        p = sub.add_parser(name)
        p.add_argument("--net", required=True)
        p.add_argument("--max-gates", type=int, default=2_000_000)
        p.add_argument("--show", type=int, default=20)
        p.add_argument("--depth", type=int, default=25)
        p.add_argument("--through-ff", action="store_true")
        if name == "counter":
            p.add_argument("--json", action="store_true")
    f = sub.add_parser("force")
    f.add_argument("--ff", required=True); f.add_argument("--value", type=int, default=0, choices=[0, 1])
    f.add_argument("--out")
    p = sub.add_parser("instrument", help="add runtime D-input force muxes to every FF")
    p.add_argument("--out", required=True)
    p.add_argument("--port-width-name", default="force_mask", help="force mask input port name")
    a = ap.parse_args()

    nl = Netlist(a.file)
    {"stats": cmd_stats, "cone": cmd_cone, "fwd": cmd_fwd, "support": cmd_support,
     "counter": cmd_counter, "force": cmd_force, "instrument": cmd_instrument}[a.cmd](nl, a)

if __name__ == "__main__":
    main()
