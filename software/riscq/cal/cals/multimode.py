"""The multimode (transmon + cavity modes) calibrations:
a sideband swap on another line is a flat-top gate whose length, frequency and amplitude are
swept — `LengthRabi`, `Chevron`, `ErrorAmplification` — with the photon prep / read-back as
`prep` / `unprep` gate lists and `chi()` composing two T2 runs. The same classes serve the qubit
line (a gate spec `'x'` on `line='qubit'`)."""

from __future__ import annotations

import math

import numpy as np

from riscq.cal import base
from riscq.cal.analysis.estimators import chevron, errormap, length_rabi
from riscq.cal.axes import Axis, Param
from riscq.cal.base import Result
from riscq.cal.calibration import Calibration, Estimate
from riscq.cal.cals.single import T2
from riscq.cal.experiment import Series
from riscq.cal.gates import resolve
from riscq.cal.sequence import Gate, Repeat
from riscq.map import pack16
from riscq.pulses import Pulse, envelopes, units

PREP_f = ("x", "EF/x")                                   # |f, 0>   (QICK's PREP_f)
PREP_M = ("x", "EF/x", "transition/f0-g1/pi")           # one photon in M (prep_man_photon)
READ_M = ("transition/f0-g1/pi", "EF/x")                # the photon back onto the qubit


def _parent(spec: str) -> str:
    return spec.rsplit("/", 1)[0]


def _swap(cfg, q, gate: str, durs: tuple, m) -> tuple:
    """A length sweep `durs` = (lo, hi, points) seconds of `gate` → (the gate to play, the
    on-core length axis, its pieces per play, the frequency / π-length / π/2-length paths).
    A `mode/…` / `transition/…` spec is the stored flat-top, swept per body piece.
    A transmon gate (`'x'`, `'EF/x'`) is swept as a SQUARE pulse of that gate's amplitude
    and carrier, as long as the axis's longest point (the stored envelope has one fixed length),
    and its lengths are proposed as `<gate>/dur` and `<gate>90/dur` — the π and π/2 times of a
    square pulse, so apply them to a square gate only."""
    lo, hi, n = durs
    if gate.startswith(("mode/", "transition/")):
        p, rg = _parent(gate), resolve(cfg, q, gate, m)
        reps = rg.pulse.reps if rg.flat else 1
        return gate, Axis.dur(lo / reps, hi / reps, int(n), m), reps, f"{p}/freq", f"{p}/pi", f"{p}/hpi"
    assert gate in ("x", "EF/x"), f"a transmon length sweep takes 'x' or 'EF/x', got {gate!r}"
    f_path = f"qubit/{q}/{'EF/' if gate.startswith('EF/') else ''}freq"
    ax = Axis.dur(lo, hi, int(n), m)
    probe = Pulse(envelopes.square(int(ax.codes.max()) * base.gate_ch(m, q).samples_per_line),
                  float(cfg[f"qubit/{q}/{gate}/amp"]), float(cfg[f_path]))
    return probe, ax, 1, f_path, f"qubit/{q}/{gate}/dur", f"qubit/{q}/{gate}90/dur"


class LengthRabi(Calibration):
    """The swap length: `gate` (a flat-top spec, e.g. `'mode/M1/pi'`) played with
    its flat length swept on-core; the damped cosine's first extremum is the π length, `hpi = pi −
    T/4`. Proposes `<parent>/pi` and `<parent>/hpi`; a transmon gate (`'x'`, `'EF/x'`) is swept
    as a square pulse and proposes `<gate>/dur` / `<gate>90/dur` (`_swap`). `durs` = (lo, hi,
    points) seconds."""

    def __init__(self, cfg, qubits, gate, durs=(20e-9, 2e-6, 100), shots=64, **kw):
        kw.setdefault("readout", "mapback")
        super().__init__(cfg, qubits, shots, **kw)
        self.gate, self.durs = gate, durs

    def axes(self, q, m):
        self._play, ax, self._reps, _, self._pi, self._hpi = _swap(self.cfg, q, self.gate, self.durs, m)
        return (ax,)

    def sequence(self, q, x):
        return [Gate(self._play, dur=x[0])]

    def analyze(self, q, s: Series, m) -> Estimate:
        x = np.asarray(s.codes[0], float) * self._reps                 # the flat length (batches)
        est = length_rabi(x, s.y, m, self._pi, self._hpi)
        est.data["x"] = x
        return est


class Chevron(Calibration):
    """Frequency × length: host reruns over the gate's carrier (`span`, `points`)
    × the on-core length sweep; per-row damped cosines, contrast → `<parent>/freq`, period →
    `<parent>/{pi, hpi}`."""

    def __init__(self, cfg, qubits, gate, span=2e6, points=11, durs=(20e-9, 2e-6, 25), shots=64, **kw):
        kw.setdefault("readout", "mapback")
        super().__init__(cfg, qubits, shots, **kw)
        self.gate, self.span, self.points, self.durs = gate, float(span), int(points), durs

    def params(self, q, m):
        self._play, self._ax, self._reps, self._fp, self._pi, self._hpi = \
            _swap(self.cfg, q, self.gate, self.durs, m)
        f0 = float(self.cfg[self._fp])
        self._freqs = f0 + np.linspace(-self.span / 2, self.span / 2, self.points)
        self._f = Param("f", tuple(units.freq_to_code(f, m.params) for f in self._freqs))
        return (self._f,)

    def axes(self, q, m):
        return (self._ax,)

    def sequence(self, q, x):
        return [Gate(self._play, dur=x[0], freq=self._f)]

    def analyze(self, q, s: Series, m) -> Estimate:
        x = np.asarray(s.codes[0], float) * self._reps
        rows = [s.y[(c,)] for c in self._f.values]
        est = chevron(self._freqs, x, rows, m, self._fp, self._pi, self._hpi)
        est.data.update(x=x, y=np.array(rows), freqs=self._freqs)
        return est


class ErrorAmplification(Calibration):
    """Error amplification: a train of `n·2` plays of `gate` per rerun over
    `n ∈ range(n_start, n_pulses + n_step, n_step)`, the knob (`'amp'` or `'freq'`) swept on-core;
    the frequency train flips the phase by π every pulse (an echo). Populations multiplied over n,
    Gaussian-fitted → `<parent>/{amp | freq}`."""

    def __init__(self, cfg, qubits, gate, knob="amp", span=0.3, points=41, n_pulses=10, n_step=2,
                 n_start=1, shots=64, **kw):
        assert knob in ("amp", "freq"), f"knob must be 'amp' or 'freq', got {knob!r}"
        kw.setdefault("readout", "mapback")
        super().__init__(cfg, qubits, shots, **kw)
        self.gate, self.knob, self.span, self.points = gate, knob, float(span), int(points)
        self.ns = tuple(range(int(n_start), int(n_pulses) + int(n_step), int(n_step)))

    def _path(self, q) -> str:
        return f"{_parent(self.gate)}/{self.knob}"

    def params(self, q, m):
        self._n = Param("n", self.ns)
        return (self._n,)

    def axes(self, q, m):
        v = float(self.cfg[self._path(q)])
        if self.knob == "amp":
            return (Axis.amp(v * (1 - self.span), min(1.0, v * (1 + self.span)), self.points),)
        return (Axis.freq(v - self.span / 2, v + self.span / 2, self.points, m),)

    def sequence(self, q, x):
        if self.knob == "amp":
            body = [Gate(self.gate, amp=x[0]), Gate(self.gate, amp=x[0])]
        else:
            body = [Gate(self.gate, freq=x[0]), Gate(self.gate, freq=x[0], phase=math.pi)]
        return [Repeat(self._n, body)]

    def analyze(self, q, s: Series, m) -> Estimate:
        rows = {n: s.y[(n,)] for n in self.ns}
        if self.knob == "amp":
            x = np.asarray(s.codes[0], float)
            est = errormap(x, rows, self._path(q), to_value=lambda c: float(c / units.AMP_SCALE))
        else:
            x = np.asarray(s.x[0], float)
            est = errormap(x, rows, self._path(q))
        est.data.update(x=x, y=np.array(list(rows.values())))
        return est


def chi(cfg, q, mode: str, drv, **kw) -> tuple:
    """The dispersive shift: two T2 runs, without and with one photon in `mode`
    (its `prep` = `mode/<m>/prep` gate list, default PREP_M), χ = the fringe-frequency difference;
    proposes `mode/<m>/chi_ge` (or `chi_ef` with `gate='EF/X90'`). Returns (Result, χ Hz)."""
    gate = kw.pop("gate", "X90")
    prep = tuple(cfg.get(f"mode/{mode}/prep", list(PREP_M)))
    a = T2(cfg, q, gate=gate, **kw).run(drv)
    b = T2(cfg, q, gate=gate, prep=prep, **kw).run(drv)
    if not (a.ok and b.ok):
        return Result(False, {"without": a.data, "with": b.data}, {"without": a.fit, "with": b.fit},
                      {}, cfg, f"chi {mode}"), math.nan
    m = base.socmap(drv)
    fs = m.params.dsp_freq_hz
    delta = (b.fit[q].value - a.fit[q].value) * fs               # cycles/batch → Hz
    key = "chi_ef" if gate.startswith("EF/") else "chi_ge"
    return Result(True, {"without": a.data, "with": b.data}, {"without": a.fit, "with": b.fit},
                  {f"mode/{mode}/{key}": float(delta)}, cfg, f"chi {mode}"), float(delta)
