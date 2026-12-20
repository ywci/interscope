# src/isir/utils/memory.py
# 
# Helpers for ISIR memory state: declared depth and initial fill value.
# 
# A memory state may declare ``initial`` (schema-allowable for any state).  For
# memories it is interpreted as the fill value of every cell: the default is 0
# (all-zero memory), matching the reference interpreter's 0-default reads and the
# zero-filled theorem/Koika initial state.

import re
from typing import Any


def memory_depth(data_type: Any) -> int:
    """Declared depth from a memory data_type (string or dict form), or 0."""
    if isinstance(data_type, dict):
        d = data_type.get("depth")
        return int(d) if d is not None else 0
    m = re.match(r"memory\(.*,\s*(\d+)\)\s*$", str(data_type))
    return int(m.group(1)) if m else 0


def memory_initial_fill(state: Any) -> int:
    """Fill value for a memory's cells (default 0)."""
    init = getattr(state, "initial", None)
    if init is None:
        return 0
    if isinstance(init, bool):
        return int(init)
    try:
        return int(init)
    except (TypeError, ValueError):
        return 0


def memory_policy(spec_module) -> str:
    """How the initial memory state is established.

    "none"              : the design has no memory state.
    "reset_initialized" : a reset covers every memory (the direct RTL zeroes
                          / fills the arrays in its reset branch).
    "assume_initialized": no reset covers the memories; the initial state is
                          assumed (dynamic/refinement claims must say so).
    """
    mems = [s for s in getattr(spec_module, "state_ops", []) or []
            if getattr(s, "kind", "") == "memory"]
    if not mems:
        return "none"
    resets = getattr(spec_module, "resets", []) or []
    if resets:
        aff = resets[0].get("affects", "all") if isinstance(resets[0], dict) else "all"
        if aff == "all":
            return "reset_initialized"
        if isinstance(aff, list) and all(m.state_name in aff for m in mems):
            return "reset_initialized"
    return "assume_initialized"
