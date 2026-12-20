# pmu specification

## Inputs

| Name | Type |
|------|------|
| `ev_inc` | bits<4> |
| `ev_clear` | bool |

## State

| Name | Kind | Type | Initial |
|------|------|------|---------|
| `ev_count` | register | bits<16> | 0 |

## Behavior (rules)

- **ev_accumulate** — when not (ev_clear) and ev_inc > 0, set `ev_count` to `ev_count` + ev_inc.
- **ev_reset** — when ev_clear, set `ev_count` to 0.

## Properties

- **ev_count_bounded** (invariant): always, `ev_count` < 65536.
- **ev_accounting** (transition): after each step, if not (ev_clear) and ev_inc > 0, then `ev_count` equals prev(ev_count) + ev_inc.
- **ev_clear_clears** (transition): after each step, if ev_clear, then `ev_count` equals 0.
