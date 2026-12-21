#!/usr/bin/env python
"""Independent golden-binary check of the CV32E40P byte-addressed replay image.

Usage: python cv32e40p_golden_check.py <repository root> <waves.fsdb> <golden hello-world.hex> <replay byte image> <out.json>
Scope definitions (word = 4-byte aligned unit, index = byte_address // 4):
  fetch words    : words requested on the instruction OBI port
  data-read words: words read on the data OBI port that were not instruction fetches
  written words  : words written on the data port at least once (excluded: read-only scope only)
"""
import sys, json, copy, tempfile, pathlib, yaml
tm, fsdb, golden, image, out = sys.argv[1:6]
sys.path.insert(0, tm)
from engine import extract
S = pathlib.Path(tm) / "subsystems/cv32e40p"
dc, dp = (yaml.safe_load(open(S / n)) for n in ("config_data.yaml", "protocol_data.yaml"))
ic, ip = (yaml.safe_load(open(S / n)) for n in ("config.yaml", "protocol.yaml"))
with tempfile.TemporaryDirectory() as t:
    vcd = pathlib.Path(t) / "c.vcd"; extract.fsdb_to_vcd(fsdb, vcd)
    pw = copy.deepcopy(dp); pw["qualifier"]["request"]["filters"] = [{"role": "data_we", "in": [1]}]
    wtx = extract.extract_transactions(vcd, dc, pw)
    rtx = extract.extract_transactions(vcd, dc, dp)
    itx = extract.extract_transactions(vcd, ic, ip)
def parse(path):
    mem, a = {}, 0
    for l in open(path):
        l = l.strip()
        if not l: continue
        if l[0] == "@": a = int(l[1:], 16); continue
        for tok in l.split(): mem[a] = int(tok, 16); a += 1
    return mem
g, r = parse(golden), parse(image)
W = {t["fields"]["address"] // 4 for t in wtx}
F = {t["fields"]["address"] // 4 for t in itx}
D = {t["fields"]["address"] // 4 for t in rtx} - F
def full(w, m): return all((w * 4 + i) in m for i in range(4))
def exact(w): return all(r[w * 4 + i] == g[w * 4 + i] for i in range(4))
def score(words):
    cand = [w for w in words if w not in W and full(w, r) and full(w, g)]
    ok = [w for w in cand if exact(w)]
    return {"unique_words": len(words), "read_only_compared": len(cand), "byte_exact": len(ok), "mismatching": len(cand) - len(ok),
            "excluded_written": sum(1 for w in words if w in W), "not_in_golden_or_partial": len([w for w in words if w not in W]) - len(cand)}
res = {"raw_transactions": len(itx) + len(rtx), "instr_fetch_requests": len(itx), "data_read_requests": len(rtx), "data_write_requests": len(wtx),
       "replay_image_bytes": len(r), "replay_image_distinct_words": len({a // 4 for a in r}), "written_words": len(W),
       "instruction_fetch_words": score(F), "data_read_only_words": score(D),
       "unaligned_data_read_requests": sum(1 for t in rtx if t["fields"]["address"] % 4)}
json.dump(res, open(out, "w"), indent=2); print(json.dumps(res, indent=2))
