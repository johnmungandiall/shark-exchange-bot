# Max Gap — Target Ladder Next-Rung Logic

Date: 2026-11-26
Status: implemented 2026-11-26.

## 1. What this describes

The `Max gap` / `Max gap value (INR)` settings in the dashboard (editable by
the user) control how high the **next target rung** may sit after a square-off.
All numbers below are examples only — every value is a user setting, never
hardcoded.

## 2. Settings involved (defaults shown)

- `step` — the ladder step, default `200` INR
- `max_gap_enabled` — default `true`
- `max_gap` — default `400` INR

## 3. Current behaviour (as implemented in `sharkbot/guards.py`, `TargetLadder.on_square_off`)

```
next_rung = PNL + step
if max_gap_enabled and next_rung > PNL + max_gap:
    next_rung = PNL + max_gap   # pulled down, never up
```

Example: loss 60, step 100 → `next_rung = -60 + 100 = 40`.
The loss is *not* added back — it is already inside PNL, so the rung lowers with
the loss.

## 4. Desired behaviour (user requirement)

- If the closed trade is at a **loss**: `next_rung = step + loss`
  (e.g. loss 60, step 100 → **160** — recover the loss before stepping again).
- If it closed at a **profit**: `next_rung = PNL + step` (unchanged).
- Cap: the computed rung must **never exceed `max_gap`**. If it does, use
  `max_gap` itself as the target.
  (e.g. max_gap 120, step 100, loss 60 → computed 160 > 120 → target = 120)

## 5. Implementation point

`sharkbot/guards.py` → `TargetLadder.on_square_off` — replace the current PNL
based ceiling with the loss-aware computation and the absolute `max_gap` cap.
Tests in `tests/test_guards.py` must be updated to match.
