#!/usr/bin/env python3
# scripts/gate_parallel.py
#
# Parallel (multi-process) SAT-gate runner over a spec corpus.
#
# The gate is a pure function of the spec: independent specs are run in
# separate processes (ProcessPoolExecutor).  The on-disk caches
# (sat_cache_store) are content-keyed and written atomically, so workers can
# share them safely.  This is the generic way to cut wall-clock for corpora
# with several independent hard specs (e.g. the four line_swmr families).
#
# Usage:
#   PYTHONPATH=src .venv/bin/python scripts/gate_parallel.py 'examples/*/*.isir' --jobs 4
#   PYTHONPATH=src .venv/bin/python scripts/gate_parallel.py \
#       '/path/to/specs/**/*.isir' --external-loader \
#       --loader-path /path/to/houdini-trainer/src --jobs 4
#
# Output: one JSON line per spec (spec, n, counts, sec) + a TOTAL summary.
# --out writes the same records to a JSONL file.

import argparse
import glob
import json
import os
import sys
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path


def _load_spec(path, external_loader, loader_path=None):
    if external_loader:
        # Specs of an external benchmark are loaded through an optional
        # "spec loader" bridge package (houdini_trainer); --loader-path (or
        # $ISIR_SPEC_LOADER_PATH) adds its source dir to sys.path.
        h = loader_path or os.environ.get("ISIR_SPEC_LOADER_PATH")
        if h and str(h) not in sys.path:
            sys.path.insert(0, str(h))
        from houdini_trainer.interscope_client import ensure_path
        ensure_path()
        from houdini_trainer.eval import load_spec_module
        return load_spec_module(path)
    from isir.parser.parser import parse_isir
    from isir.lowering.ast_to_isir import convert_ast_to_isir_module
    return convert_ast_to_isir_module(parse_isir(Path(path)).module)


def gate_one(job):
    """Worker: run the gate on one spec file and return a JSON-able record."""
    path, external_loader, houdini, loader_path, hier = job
    from isir.verification.sat_gate.gate_runner import run_gate
    from isir.verification.sat_gate.gate_config import GateConfig

    t0 = time.time()
    try:
        spec = _load_spec(path, external_loader, loader_path)
        cfg = GateConfig(houdini_assembler_enabled=bool(houdini),
                         houdini_mode="property_directed",
                         hierarchical_memory_cnf_enabled=bool(hier))
        rows, _ = run_gate(spec, config=cfg)
        counts = Counter(
            getattr(r.evidence_action, "value", r.evidence_action)
            for r in rows)
        counts["cti_blocking"] = sum(
            1 for r in rows if getattr(r, "cti_blocking_proved", False))
        counts["smt_inductive"] = sum(
            1 for r in rows if getattr(r, "smt_inductive", False))
        return {"spec": getattr(spec, "name", Path(path).stem),
                "file": str(path), "n": len(rows),
                "counts": dict(counts), "sec": round(time.time() - t0, 1)}
    except Exception as e:  # noqa: BLE001
        return {"file": str(path), "error": str(e)[:200],
                "sec": round(time.time() - t0, 1)}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("pattern", nargs="?", default="examples/*/*.isir")
    ap.add_argument("--jobs", type=int,
                    default=min(8, os.cpu_count() or 1),
                    help="worker processes (0/1 = sequential)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--external-loader", action="store_true",
                    help="load specs through the optional external spec "
                         "loader bridge (houdini_trainer)")
    ap.add_argument("--loader-path", default=None,
                    help="source dir of the external loader package "
                         "(default: $ISIR_SPEC_LOADER_PATH)")
    ap.add_argument("--houdini-assembler", "--houdini", dest="houdini",
                    action="store_true", default=True,
                    help="plain single-pass Houdini lemma assembler (candidate "
                         "elimination; NOT Houdini-IC3) — default ON after GO")
    ap.add_argument("--no-houdini-assembler", "--no-houdini", dest="houdini",
                    action="store_false",
                    help="disable the Houdini assembler for this run")
    ap.add_argument("--hierarchical-memory-cnf", action="store_true",
                    help="enable hierarchical memory-CNF (small memories CNF, "
                         "big memories symbolic-indexed)")
    ap.add_argument("--out", default=None, help="JSONL output file")
    args = ap.parse_args(argv)

    files = sorted(glob.glob(args.pattern, recursive=True))
    if args.limit:
        files = files[:args.limit]
    if not files:
        print(f"no specs matched {args.pattern!r}", file=sys.stderr)
        return 1

    jobs = [(f, args.external_loader, args.houdini, args.loader_path,
             args.hierarchical_memory_cnf) for f in files]
    totals = Counter()
    records = []
    out_f = open(args.out, "w", encoding="utf-8") if args.out else None

    def emit(rec):
        records.append(rec)
        line = json.dumps(rec)
        print(line, flush=True)
        if out_f is not None:
            out_f.write(line + "\n")
            out_f.flush()
        if "counts" in rec:
            totals.update(rec["counts"])

    t_start = time.time()
    n_workers = max(1, min(args.jobs, len(jobs)))
    if n_workers <= 1 or len(jobs) == 1:
        for j in jobs:
            emit(gate_one(j))
    else:
        with ProcessPoolExecutor(max_workers=n_workers) as ex:
            futs = [ex.submit(gate_one, j) for j in jobs]
            for fut in as_completed(futs):
                emit(fut.result())
    if out_f is not None:
        out_f.close()

    print("TOTAL", json.dumps(dict(totals)),
          f"{time.time() - t_start:.1f}s", f"jobs={n_workers}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
