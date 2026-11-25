"""Strategy inputs the operator may change from the dashboard.

The engine's tunables live in :class:`sharkbot.engine.EngineParams`.  This
module is the single place that decides *which* of them the dashboard may edit,
what each one is called in plain words, and what counts as a usable value.

Putting the descriptor here — rather than in the page or the HTTP layer — means
the bounds and the validation are enforced once, no matter which entry point an
update arrives through.  A bad number is rejected before it can reach a live
Base Line.
"""

from __future__ import annotations

import dataclasses
import math
from dataclasses import dataclass
from typing import Any

from .engine import EngineParams


@dataclass(frozen=True)
class Tunable:
    """One editable strategy input."""

    name: str
    label: str
    unit: str
    minimum: float
    maximum: float
    step: float
    is_int: bool = False
    help: str = ""


# The four inputs that decide where the line sits and how it trails.  Bounds are
# deliberately generous — they exist to catch a slipped decimal point, not to
# second-guess a deliberate calibration.
TUNABLES: tuple[Tunable, ...] = (
    Tunable(
        name="offset_pct",
        label="Breakout distance",
        unit="%",
        minimum=0.0001,
        maximum=100.0,
        step=0.001,
        help=(
            "How far price must move past the Base Line to enter. "
            "Upper = base x (1 + d), lower = base x (1 - d)."
        ),
    ),
    Tunable(
        name="trail_pct",
        label="Trailing distance",
        unit="%",
        minimum=0.0,
        maximum=100.0,
        step=0.001,
        help=(
            "How far the Base Line follows the best price once in a trade. "
            "The line sits (breakout + trailing) away from it."
        ),
    ),
    Tunable(
        name="bottom_trail_pct",
        label="Bottom trail (flat)",
        unit="%",
        minimum=0.0,
        maximum=100.0,
        step=0.001,
        help=(
            "While flat, the line may only ratchet DOWN, this far above the "
            "lowest price seen. Set 0 to switch the flat trail off."
        ),
    ),
    Tunable(
        name="seed_ticks",
        label="Seed ticks",
        unit="ticks",
        minimum=1,
        maximum=1000,
        step=1,
        is_int=True,
        help="Distinct prices needed before the Base Line forms.",
    ),
)

_BY_NAME: dict[str, Tunable] = {spec.name: spec for spec in TUNABLES}


def tunables_view() -> list[dict[str, Any]]:
    """The descriptor as plain JSON, so the page can build its own inputs."""
    return [
        {
            "name": spec.name,
            "label": spec.label,
            "unit": spec.unit,
            "min": spec.minimum,
            "max": spec.maximum,
            "step": spec.step,
            "is_int": spec.is_int,
            "help": spec.help,
        }
        for spec in TUNABLES
    ]


def params_dict(params: EngineParams) -> dict[str, Any]:
    """Just the editable values of ``params``."""
    return {spec.name: getattr(params, spec.name) for spec in TUNABLES}


def _coerce(spec: Tunable, raw: object) -> float | int:
    if isinstance(raw, bool):
        raise ValueError(f"{spec.label} must be a number, not a yes/no value")
    if isinstance(raw, str):
        text = raw.strip().replace(",", "")
        if not text:
            raise ValueError(f"{spec.label} cannot be empty")
        raw = text
    try:
        number = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{spec.label} must be a number, got {raw!r}") from exc
    if not math.isfinite(number):
        raise ValueError(f"{spec.label} must be a finite number, got {raw!r}")
    if spec.is_int:
        if abs(number - round(number)) > 1e-9:
            raise ValueError(f"{spec.label} must be a whole number, got {raw!r}")
        number = int(round(number))
    if number < spec.minimum:
        raise ValueError(
            f"{spec.label} must be at least {spec.minimum:g} {spec.unit}, got {number:g}"
        )
    if number > spec.maximum:
        raise ValueError(
            f"{spec.label} must be at most {spec.maximum:g} {spec.unit}, got {number:g}"
        )
    return number


def apply_tunables(params: EngineParams, updates: object) -> EngineParams:
    """Return a NEW validated ``EngineParams``; never mutates the live one.

    Building the replacement first and validating it means a rejected edit
    leaves the engine exactly as it was.
    """
    if not isinstance(updates, dict):
        raise ValueError("expected an object of strategy input values")
    if not updates:
        raise ValueError("no strategy input values were sent")

    unknown = sorted(name for name in updates if name not in _BY_NAME)
    if unknown:
        raise ValueError(
            "unknown strategy input(s): "
            + ", ".join(unknown)
            + " — editable: "
            + ", ".join(_BY_NAME)
        )

    coerced = {name: _coerce(_BY_NAME[name], raw) for name, raw in updates.items()}
    candidate = dataclasses.replace(params, **coerced)
    candidate.validate()
    return candidate


def describe_params(params: EngineParams) -> str:
    """One line for the log: what the line is now tuned to."""
    trail = params.offset_pct + params.trail_pct
    return (
        f"breakout {params.offset_pct:g}% · trailing {params.trail_pct:g}% "
        f"(line sits {trail:g}% back) · flat trail {params.bottom_trail_pct:g}% "
        f"· seed {params.seed_ticks} tick(s)"
    )
