# src/isir/verification/sat_gate/sat_cache_store.py
#
# Persistent cache for compiled transition fragments: the bit-blasted T
# relation is a pure function of (transitions, widths, logic), so its DIMACS
# clauses + symbol table are stored under build/sat_cache/ keyed by a content
# hash.  Cold processes (fresh verify runs) reuse the compilation work.

import hashlib
import json
import pickle
from pathlib import Path
from typing import Dict, List, Optional, Tuple

try:
    from isir.utils.config_loader import get_project_root
    _ROOT = get_project_root()
except Exception:  # pragma: no cover
    _ROOT = Path.cwd()
_CACHE_DIR = _ROOT / "build" / "sat_cache"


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
    except Exception:
        pass
