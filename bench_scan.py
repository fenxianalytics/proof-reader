"""Scan benchmark: how well does the proofer handle a PRINT-AND-SCAN sample against the approved PDF?

    python bench_scan.py                 # prints recall and false alarms, writes results/bench_scan.json
    python bench_scan.py --compare results/bench_scan.json   # after a change: what got better / worse
    python bench_scan.py --profiles flatbed600 phone --workers 4

Each sample from the answer key (text / barcode / graphic defects of major or critical weight, single page) is printed
and scanned by scansim.py (halftone print of the real ink plates, then a flatbed or phone capture; see its profiles)
and compared with the approved PDF. Clean scans of every master must come back with nothing serious. Simulated scans
are only a proxy: real scans need to be added before any claim about real-world accuracy.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import zlib
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

import scansim
from proofer import Config, compare
from proofer.compare import SEV_RANK, _inter, _pad
from proofer.pdf import Document

ROOT = Path(__file__).parent
S = ROOT / "samples"


def _window(rng, pw, ph, regions):
    """The part of the page a 'panel' scan covers (pt): 55-75 % of each side, holding every defect region."""
    w, h = pw * rng.uniform(0.55, 0.75), ph * rng.uniform(0.55, 0.75)
    if regions:
        ux0, uy0 = min(r[0] for r in regions), min(r[1] for r in regions)
        ux1, uy1 = max(r[2] for r in regions), max(r[3] for r in regions)
        w, h = max(w, ux1 - ux0 + 20), max(h, uy1 - uy0 + 20)
        x0 = rng.uniform(max(0, ux1 + 10 - w), max(0, min(ux0 - 10, pw - w)) + 1e-6)
        y0 = rng.uniform(max(0, uy1 + 10 - h), max(0, min(uy0 - 10, ph - h)) + 1e-6)
    else:
        x0, y0 = rng.uniform(0, pw - w), rng.uniform(0, ph - h)
    return [x0, y0, min(pw, x0 + w), min(ph, y0 + h)]


def run(job):
    key, prof, ref, smp, defects = job
    seed = zlib.crc32(key.encode())
    window = None
    if prof == "panel":
        with Document.open(str(smp)) as d:
            r = d[0].rect
        window = _window(np.random.default_rng(seed), r.width, r.height, [d["region"] for d in defects])
    with tempfile.TemporaryDirectory() as tmp:
        scan = Path(tmp) / "scan.jpg"
        scansim.simulate(smp, scan, prof, seed=seed, window=window)
        r = compare(str(ref), str(scan), Config(), keep_images=False)
    real = [f for f in r.findings if f.severity != "info" and f.kind != "page_transform"]
    serious = [f for f in real if SEV_RANK[f.severity] >= 2]
    if not defects:
        return key, dict(kind="clean", ok=not serious, verdict=r.verdict, n=len(real), extra=[f"{f.severity} {f.category}/{f.kind}" for f in serious])
    near = lambda f, d: any(b and _inter(b, _pad(d["region"], 6)) > 0 for b in (f.bbox_a, f.bbox_b))
    hit = [any(near(f, d) for f in real) for d in defects]
    spurious = [f"{f.severity} {f.category}/{f.kind}" for f in serious if not any(near(f, d) for d in defects)]
    return key, dict(kind="defect", ok=all(hit), found=sum(hit), of=len(hit), verdict=r.verdict, n=len(real), extra=spurious)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--compare")
    ap.add_argument("--profiles", nargs="+", default=["flatbed600", "flatbed300", "panel", "a4bed", "phone"], choices=sorted(scansim.PROFILES))
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) // 2))
    ap.add_argument("--out", default=str(ROOT / "results" / "bench_scan.json"))
    a = ap.parse_args()
    key = json.loads((S / "answer_key.json").read_text(encoding="utf-8"))["pairs"]
    defects = [p for p in key if p["kind"] == "defect" and p["a"].startswith("master") and "imageonly" not in p["b"] and "flatten" not in p["name"]
               and all(d["page"] == 0 and d["region"] and d["expected_categories"][0] in ("text", "barcode", "graphic") and SEV_RANK[d["min_severity"]] >= 2 for d in p["defects"])]

    def pages(f):
        with Document.open(str(S / f)) as d:
            return len(d)
    masters = sorted({p["a"] for p in key if p["a"].startswith("master") and "imageonly" not in p["a"] and pages(p["a"]) == 1})
    defects = [p for p in defects if p["a"] in masters]  # a single scanned page can't stand in for a multi-page file
    jobs = []
    for prof in a.profiles:
        jobs += [(f"{prof}|clean|{m}", prof, S / m, S / m, []) for m in masters]
        jobs += [(f"{prof}|defect|{p['name']}", prof, S / p["a"], S / p["b"], p["defects"]) for p in defects]
    with ProcessPoolExecutor(a.workers) as ex:
        res = dict(ex.map(run, jobs))
    for prof in a.profiles:
        n_c = [v for k, v in res.items() if k.startswith(prof + "|") and v["kind"] == "clean"]
        n_d = [v for k, v in res.items() if k.startswith(prof + "|") and v["kind"] == "defect"]
        print(f"[{prof}] clean scans quiet: {sum(v['ok'] for v in n_c)}/{len(n_c)} | defects found: {sum(v['found'] for v in n_d)}/{sum(v['of'] for v in n_d)} "
              f"({sum(v['ok'] for v in n_d)}/{len(n_d)} pairs fully) | defect pairs with serious spurious findings: {sum(bool(v['extra']) for v in n_d)}/{len(n_d)} "
              f"| findings per scan: {np.mean([v['n'] for v in n_c + n_d]):.1f}", flush=True)
    if a.compare:
        old = json.loads(Path(a.compare).read_text(encoding="utf-8"))
        for k, v in res.items():
            o = old.get(k)
            if o and (o["ok"] != v["ok"] or bool(o["extra"]) != bool(v["extra"])):
                print(f"  CHANGED {k}: ok {o['ok']}->{v['ok']}  spurious {len(o['extra'])}->{len(v['extra'])}")
    else:
        Path(a.out).parent.mkdir(exist_ok=True)
        Path(a.out).write_text(json.dumps(res, indent=1), encoding="utf-8")
        for k, v in res.items():
            if not v["ok"] or v["extra"]:
                print(f"  {k}: {'MISSED ' if v['kind'] == 'defect' and not v['ok'] else ''}{len(v['extra'])} serious extra {sorted(set(v['extra']))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
