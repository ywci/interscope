# src/isir/verification/sat_gate/sat_cache_store.py
#
# Persistent cache for compiled transition fragments: the bit-blasted T
# relation is a pure function of (transitions, widths, logic), so its DIMACS
# clauses + symbol table are stored under build/sat_cache/ keyed by a content
# hash.  Cold processes (fresh verify runs) reuse the compilation work.

import hashlib
import json
import os
import pickle
from pathlib import Path
from typing import Dict, List, Optional, Tuple

try:
    from isir.utils.config_loader import get_project_root
    _ROOT = get_project_root()
except Exception:  # pragma: no cover
    _ROOT = Path.cwd()

_CACHE_DIR = Path(os.environ.get("ISIR_SAT_CACHE_DIR",
                                str(_ROOT / "build" / "sat_cache")))
_MAX_CACHE_FILES = 4096


def _evict_if_needed() -> None:
    """Evict the oldest cache files when the directory exceeds the cap."""
    try:
        if not _CACHE_DIR.is_dir():
            return
        files = sorted(_CACHE_DIR.iterdir(),
                       key=lambda p: p.stat().st_mtime)
        excess = len(files) - _MAX_CACHE_FILES
        for p in files[:excess] if excess > 0 else []:
            try:
                p.unlink()
            except OSError:
                pass
    except Exception:
        pass


def fragment_key(transitions: Dict[str, str], widths: Dict[str, int],
                 logic: str) -> str:
    payload = json.dumps(
        {"t": sorted(transitions.items()), "w": sorted(widths.items()),
         "l": logic}, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def load_fragment(key: str) -> Optional[Dict]:
    path = _CACHE_DIR / f"{key}.pickle"
    try:
        with open(path, "rb") as f:
            return pickle.load(f)
    except Exception:
        return None


def save_fragment(key: str, data: Dict) -> None:
    try:
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = _CACHE_DIR / f"{key}.tmp"
        with open(tmp, "wb") as f:
            pickle.dump(data, f)
        tmp.replace(_CACHE_DIR / f"{key}.pickle")
        _evict_if_needed()
    except Exception:
        pass


def cert_key(inv_str: str, init, transitions, widths) -> str:
    """Content hash of the T3 certification inputs (invariant + the ISIR-level
    init/transitions/widths that the base+step CNF and the dual-encoder are
    pure functions of)."""
    payload = json.dumps(
        {"inv": inv_str, "init": sorted(init.items()),
         "t": sorted(transitions.items()), "w": sorted(widths.items())},
        sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def load_cert(key: str) -> Optional[bool]:
    """Return the cached T3 ``certified`` bool, or None on a miss."""
    path = _CACHE_DIR / f"cert_{key}.json"
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f).get("certified")
    except Exception:
        return None


def save_cert(key: str, certified: bool) -> None:
    try:
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = _CACHE_DIR / f"cert_{key}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"certified": certified}, f)
        tmp.replace(_CACHE_DIR / f"cert_{key}.json")
        _evict_if_needed()
    except Exception:
        pass


def cti_key(inv_str: str, init, transitions, widths, cti_probe_k: int) -> str:
    """Content hash of the CTI-probe inputs (invariant + ISIR-level + bound)."""
    payload = json.dumps(
        {"inv": inv_str, "init": sorted(init.items()),
         "t": sorted(transitions.items()), "w": sorted(widths.items()),
         "k": cti_probe_k},
        sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def load_cti(key: str):
    """Return the cached ``(reachable, replay)`` tuple, or None on a miss."""
    path = _CACHE_DIR / f"cti_{key}.json"
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
            return (d.get("reachable"), bool(d.get("replay", False)))
    except Exception:
        return None


def save_cti(key: str, reachable, replay: bool) -> None:
    try:
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = _CACHE_DIR / f"cti_{key}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"reachable": reachable, "replay": replay}, f)
        tmp.replace(_CACHE_DIR / f"cti_{key}.json")
        _evict_if_needed()
    except Exception:
        pass


def result_key(payload: dict) -> str:
    """Content hash of a JSON payload (for a generic string-status result)."""
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:24]


def load_result(prefix: str, key: str) -> Optional[str]:
    """Return the cached status string (e.g. sat/unsat/unknown), or None."""
    path = _CACHE_DIR / f"{prefix}_{key}.json"
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f).get("status")
    except Exception:
        return None


def save_result(prefix: str, key: str, status: str) -> None:
    try:
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = _CACHE_DIR / f"{prefix}_{key}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"status": status}, f)
        tmp.replace(_CACHE_DIR / f"{prefix}_{key}.json")
        _evict_if_needed()
    except Exception:
        pass
