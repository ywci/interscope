#!/usr/bin/env python3
# scripts/ic3_backend_bench.py
#
# Benchmark the IC3/PDR backends (abc_pdr via sby, rIC3) on our MC RTL.
#
# Usage:
#   PYTHONPATH=src .venv/bin/python scripts/ic3_backend_bench.py [--timeout 30]
#       [--backends abc_pdr,ric3] [--out FILE] [--root build/verify]

import argparse
import json
from pathlib import Path


def discover(root: Path):
    out = []
    for f in sorted(root.glob("*/model_check/rtl/*.v")):
        design = f.parts[-4]
        if f.name == f"{design}.v":
            continue
        out.append((design, f.stem[len(design) + 1:], f))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="build/verify")
    ap.add_argument("--timeout", type=int, default=30)
    ap.add_argument("--backends", default="abc_pdr,ric3")
    ap.add_argument("--out", default=None)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args(argv)

    from isir.verification.model_checker import run_ic3_model_check

    benches = discover(Path(args.root))
    if args.limit:
        benches = benches[:args.limit]
    backends = [b.strip() for b in args.backends.split(",") if b.strip()]
    rows = []
    for design, prop, f in benches:
        for backend in backends:
            try:
                r = run_ic3_model_check(f, design, backend=backend,
                                        timeout=args.timeout)
                row = {"design": design, "property": prop, "backend": backend,
                       "status": r.get("status"), "success": r.get("success"),
                       "duration": round(float(r.get("duration") or 0.0), 2),
                       "error": r.get("error")}
            except Exception as e:  # noqa: BLE001
                row = {"design": design, "property": prop, "backend": backend,
                       "status": "error", "success": False, "duration": 0.0,
                       "error": str(e)}
            rows.append(row)
            print(f"{design}:{prop} {backend}: {row['status']} "
                  f"({row['duration']}s)")

    summary = {}
    for b in backends:
        rs = [r for r in rows if r["backend"] == b]
        summary[b] = {
            "total": len(rs),
            "proved": sum(r["status"] == "proved" for r in rs),
            "disproved": sum(r["status"] == "disproved" for r in rs),
            "inconclusive": sum(r["status"] == "inconclusive" for r in rs),
            "error": sum(r["status"] == "error" for r in rs),
            "seconds": round(sum(r["duration"] for r in rs), 2),
            "max_seconds": max([r["duration"] for r in rs] or [0]),
        }
    print(json.dumps(summary, indent=2))
    if args.out:
        Path(args.out).write_text(json.dumps(
            {"timeout": args.timeout, "backends": backends, "rows": rows,
             "summary": summary}, indent=2))


if __name__ == "__main__":
    main()
