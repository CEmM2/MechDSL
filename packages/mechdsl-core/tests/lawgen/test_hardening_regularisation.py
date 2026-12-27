"""Tests for the smooth regularisation of hardening powers (``GuardShift``).

A fractional power of the accumulated plastic strain in the hardening factor
``R`` is shifted, ``(p + c)**n -> (p + c + eps)**n``, before ``R`` is
differentiated, so the emitted ``get_dR`` is the exact derivative of the emitted
``get_R`` down to ``p = 0``. These tests run the emitted carrier source itself:
once with a stand-in ``taichi`` module that maps the ``ti.*`` calls onto SymPy
(symbolic check), and once onto NumPy in float64 and float32 (finite-difference
check). No Taichi JIT is involved.
"""

from __future__ import annotations

import sys
import types

import numpy as np
import pytest
import sympy as sp

from mechdsl.lawgen.carrier_emitter import emit_carrier
from mechdsl.lawgen.contracts import PlasticityCarrierSpec, TiconstitTarget
from mechdsl.lawgen.guard_transforms import (
    HARDENING_REGULARISATION_DEFAULT,
    GuardFloor,
    GuardShift,
    regularise_hardening,
)
from mechdsl.lawgen.manifest import GENERATED_BY
from mechdsl.lawgen.sympy_to_taichi import TaichiGuardedPrinter

_HASH = "0" * 64
_EPS = HARDENING_REGULARISATION_DEFAULT

p, edot, T = sp.symbols("p edot T")
A, B, n, K, p0, sigma0, Q, b = sp.symbols("A B n K p0 sigma0 Q b")
C0, C1, C2, C5, E = sp.symbols("C0 C1 C2 C5 E")
a = sp.Symbol("a")

# Hardening factors of the shape the law catalogue uses: Johnson-Cook,
# Zerilli-Armstrong BCC and FCC, and Swift-Voce. The carrier signature has no
# coupled get_R(peeq, edot, T), so the Zerilli-Armstrong thermal-rate factor
# exp((-C3 + C4*log(edot))*T) stands here as the parameter E (its value at a
# fixed rate and temperature); the strain dependence is what is under test.
_LAWS: dict[str, tuple[sp.Expr, tuple[str, ...]]] = {
    "JohnsonCook": (A + B * p**n, ("A", "B", "n")),
    "ZerilliArmstrongBCC": (C0 + C1 * E + C5 * p**n, ("C0", "C1", "E", "C5", "n")),
    "ZerilliArmstrongFCC": (C0 + C2 * sp.sqrt(p) * E, ("C0", "C2", "E")),
    "SwiftVoce": (
        sigma0 + Q * (1 - sp.exp(-b * p)) + K * ((p + p0) ** n - p0**n),
        ("sigma0", "Q", "b", "K", "n", "p0"),
    ),
    # Its slope holds the term -K*p/(p + a)**2.
    "Hyperbolic": (sigma0 + K * p / (p + a), ("sigma0", "K", "a")),
}


def _spec(name: str) -> PlasticityCarrierSpec:
    R, params = _LAWS[name]
    return PlasticityCarrierSpec(
        name=name,
        parameters=params,
        expressions={"R": R, "H": sp.Integer(1), "Q": sp.Integer(1)},
        variable_bindings={"p": p, "edot": edot, "T": T},
    )


def _carrier_class(source: str, name: str, ti_ns: types.SimpleNamespace) -> type:
    """Exec an emitted carrier with ``ti_ns`` standing in for ``taichi``."""
    fake = types.ModuleType("taichi")
    fake.__dict__.update(vars(ti_ns))
    fake.data_oriented = lambda cls: cls
    fake.func = lambda fn: fn
    fake.f64 = float
    saved = sys.modules.get("taichi")
    sys.modules["taichi"] = fake
    try:
        namespace: dict[str, object] = {}
        exec(compile(source, f"<{name}>", "exec"), namespace)
    finally:
        if saved is None:
            sys.modules.pop("taichi", None)
        else:
            sys.modules["taichi"] = saved
    return namespace[name]  # type: ignore[return-value]


def _instance(cls: type, values: dict[str, object]) -> object:
    obj = cls.__new__(cls)
    for key, value in values.items():
        setattr(obj, key, value)
    return obj


_SYMPY_TI = types.SimpleNamespace(
    max=sp.Max,
    min=sp.Min,
    pow=sp.Pow,
    exp=sp.exp,
    log=sp.log,
    sqrt=sp.sqrt,
    select=lambda c, a, b_: sp.Piecewise((a, c), (b_, True)),
)


def _numpy_ti(dtype: type) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        max=np.maximum,
        min=np.minimum,
        pow=np.power,
        exp=np.exp,
        log=np.log,
        sqrt=np.sqrt,
        select=np.where,
    )


# ---------------------------------------------------------------------------
# The rewrite pass
# ---------------------------------------------------------------------------


class TestRegulariseHardening:
    def test_shifts_fractional_powers_of_the_strain(self) -> None:
        eps = sp.Float(_EPS)
        assert regularise_hardening(p**n, p) == GuardShift(p, eps) ** n
        assert regularise_hardening((p + p0) ** n, p) == GuardShift(p + p0, eps) ** n
        assert regularise_hardening(sp.sqrt(p), p) == sp.sqrt(GuardShift(p, eps))

    @pytest.mark.parametrize(
        "expr",
        [p0**n, sp.exp(-b * p), sp.log(p), p**2, (2 * p) ** n, (p0 - p) ** n, edot**n],
        ids=["parameter-power", "exp", "log", "integer-power", "scaled", "negated", "other-var"],
    )
    def test_leaves_other_nodes_to_the_hard_floors(self, expr: sp.Expr) -> None:
        assert not regularise_hardening(expr, p).atoms(GuardShift)

    def test_is_idempotent(self) -> None:
        once = regularise_hardening(A + B * p**n, p)
        assert regularise_hardening(once, p) == once

    @pytest.mark.parametrize("eps", [0.0, -1e-12, float("inf"), float("nan")])
    def test_rejects_a_non_positive_length(self, eps: float) -> None:
        with pytest.raises(ValueError, match="positive and finite"):
            regularise_hardening(p**n, p, eps)

    def test_differentiates_through_the_shift(self) -> None:
        eps = sp.Float(_EPS)
        shifted = regularise_hardening(B * p**n, p)
        expected = B * n * (p + eps) ** (n - 1)
        got = sp.diff(shifted, p).replace(GuardShift, lambda x, e: x + e)
        assert sp.simplify(got - expected) == 0

    def test_printer_renders_the_shift(self) -> None:
        printer = TaichiGuardedPrinter()
        assert printer.doprint(GuardShift(p, sp.Float(_EPS))) == "(ti.max(p, 0.0) + 1e-12)"
        assert printer.doprint(GuardShift(p, sp.Float(_EPS)) ** n) == (
            "ti.pow((ti.max(p, 0.0) + 1e-12), n)"
        )
        # GuardFloor keeps its hard-floor rendering for the uses that need it.
        assert printer.doprint(GuardFloor(p0)) == "ti.max(p0, 1e-12)"


class TestTargetKnob:
    def test_default_matches_the_hand_written_law(self) -> None:
        assert TiconstitTarget().hardening_regularisation == 1e-12

    @pytest.mark.parametrize("bad", [0.0, -1.0, float("inf"), float("nan")])
    def test_rejects_non_positive(self, bad: float) -> None:
        with pytest.raises(ValueError, match="hardening_regularisation"):
            TiconstitTarget(hardening_regularisation=bad)

    def test_rejects_non_float(self) -> None:
        with pytest.raises(TypeError, match="hardening_regularisation"):
            TiconstitTarget(hardening_regularisation=1)  # type: ignore[arg-type]

    def test_length_reaches_the_emitted_source(self) -> None:
        source = emit_carrier(
            _spec("JohnsonCook"),
            source_hash=_HASH,
            generated_by=GENERATED_BY,
            target=TiconstitTarget(hardening_regularisation=1e-9),
        ).source
        assert "ti.max(peeq, 0.0) + 1e-09" in source
        assert "1e-12" not in source


# ---------------------------------------------------------------------------
# The emitted carrier: dR is the derivative of R
# ---------------------------------------------------------------------------


# The hyperbolic law divides by the strain, so its denominators keep a hard floor;
# the finite-difference test below covers it.
@pytest.mark.parametrize("law", sorted(_LAWS.keys() - {"Hyperbolic"}))
def test_emitted_dR_is_the_symbolic_derivative_of_emitted_R(law: str) -> None:
    """Run the emitted get_R/get_dR on SymPy symbols and differentiate."""
    source = emit_carrier(_spec(law), source_hash=_HASH, generated_by=GENERATED_BY).source
    cls = _carrier_class(source, law, _SYMPY_TI)
    _, params = _LAWS[law]
    peeq = sp.Symbol("peeq", nonnegative=True)
    values = {name: sp.Symbol(f"self_{name}", positive=True) for name in params}
    obj = _instance(cls, values)
    R = obj.get_R(peeq)  # type: ignore[attr-defined]
    dR = obj.get_dR(peeq)  # type: ignore[attr-defined]
    assert sp.simplify(sp.diff(R, peeq) - dR) == 0
    # The only Max left on the strain is the clamp of the shift, which the
    # non-negative strain removes; no hard floor acts on it.
    for node in R.atoms(sp.Max) | dR.atoms(sp.Max):
        assert peeq not in node.free_symbols, node


_FD_POINTS = (0.0, 1e-15, 1e-12, 1e-9, 1e-3)


def _jc_like(source_law: str) -> tuple[str, dict[str, float]]:
    # A = C0 = sigma0 = 0 and neutral other terms isolate the power term, so the
    # finite difference resolves it in float32 as well.
    if source_law == "JohnsonCook":
        return source_law, {"A": 0.0, "B": 2.92e8, "n": 0.31}
    if source_law == "ZerilliArmstrongFCC":
        return source_law, {"C0": 0.0, "C2": 8.0e9, "E": 0.05}
    if source_law == "ZerilliArmstrongBCC":
        return source_law, {"C0": 0.0, "C1": 0.0, "E": 0.05, "C5": 2.66e8, "n": 0.289}
    if source_law == "Hyperbolic":
        return source_law, {"sigma0": 0.0, "K": 3.0e8, "a": 0.02}
    return source_law, {"sigma0": 0.0, "Q": 0.0, "b": 1.0, "K": 5.0e8, "n": 0.2, "p0": 0.0}


@pytest.mark.parametrize("dtype", [np.float64, np.float32], ids=["f64", "f32"])
@pytest.mark.parametrize("law", sorted(_LAWS))
def test_emitted_slope_matches_finite_differences(law: str, dtype: type) -> None:
    """Value and slope agree at and near p = 0, where the old floor split them."""
    source = emit_carrier(_spec(law), source_hash=_HASH, generated_by=GENERATED_BY).source
    cls = _carrier_class(source, law, _numpy_ti(dtype))
    _, values = _jc_like(law)
    obj = _instance(cls, {k: dtype(v) for k, v in values.items()})
    rel_step = 1e-3 if dtype is np.float64 else 2e-2
    tol = 1e-5 if dtype is np.float64 else 2e-3
    for p_val in _FD_POINTS:
        x = dtype(p_val)
        h = dtype(rel_step * (p_val + _EPS))
        # Second-order one-sided difference: valid at p = 0 and does not leave p >= 0.
        r0, r1, r2 = (obj.get_R(x + k * h) for k in (0, 1, 2))  # type: ignore[attr-defined]
        fd = (-3.0 * r0 + 4.0 * r1 - r2) / (2.0 * h)
        slope = obj.get_dR(x)  # type: ignore[attr-defined]
        assert np.isfinite(slope) and slope > 0
        assert abs(fd - slope) <= tol * abs(slope), (p_val, float(fd), float(slope))


def test_value_at_zero_is_the_floored_value() -> None:
    """R(0) = A + B*eps**n: unchanged from the floored law and the hand-written one."""
    source = emit_carrier(_spec("JohnsonCook"), source_hash=_HASH, generated_by=GENERATED_BY).source
    cls = _carrier_class(source, "JohnsonCook", _numpy_ti(np.float64))
    obj = _instance(cls, {"A": 9.0e7, "B": 2.92e8, "n": 0.31})
    assert obj.get_R(0.0) == pytest.approx(9.0e7 + 2.92e8 * _EPS**0.31, rel=1e-15)  # type: ignore[attr-defined]


def test_rate_factor_keeps_the_hard_floor() -> None:
    """Only R is regularised: a fractional power of edot in H is still floored."""
    m, edot0 = sp.symbols("m edot0")
    spec = PlasticityCarrierSpec(
        name="RateLaw",
        parameters=("A", "m", "edot0"),
        expressions={"R": A, "H": (edot / edot0) ** m, "Q": sp.Integer(1)},
        variable_bindings={"p": p, "edot": edot, "T": T},
    )
    source = emit_carrier(spec, source_hash=_HASH, generated_by=GENERATED_BY).source
    get_h = source.split("def get_H(self, edot):\n", 1)[1].split("\n", 1)[0]
    assert get_h.strip().startswith("return ti.pow(ti.max(edot/")
    assert get_h.strip().endswith(", 1e-12), self.m)")
    assert "0.0) + 1e-12" not in source
