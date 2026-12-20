# src/isir/utils/rule_order.py
# 
# Rule ordering used by the RTL lowerings.
# 
# ISIR documents `priority` as "higher = earlier".  The ACL2 lowering already
# sorts rules by descending priority (stable: ties keep declaration order); the
# direct and Kōika lowerings must use the same order so simultaneous-write
# resolution (later rule wins) agrees across backends.


def ordered_rules(spec_module):
    """Rules in semantic order: higher priority first, ties by declaration."""
    return sorted(
        getattr(spec_module, "rule_ops", []) or [],
        key=lambda r: r.priority if r.priority is not None else 0,
        reverse=True,
    )
