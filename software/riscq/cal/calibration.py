"""Calibration: the base every calibration class is ~25 lines on.

A subclass gives `axes(q, m)`, `sequence(q, x)` (the swept block; `prep`/`unprep` wrap it) and
`analyze(q, series, m) -> Estimate`; `run(drv)` is the one template: build the Experiment, run it,
analyze per key, return the unchanged `Result` contract (`ok/oks/data/fit/proposal/apply/plot`).
`readout` selects the Measure: 'counts' (the hardware res bit), 'mapback' (counts, with the
un-prep gates appended), 'classifier' (raw IQ + a per-qubit ClassifierN) or
'iqsum' (the IQ averaged on-core per point and projected onto one quadrature — the readout that
needs no calibrated discriminator, so it can run before `ReadoutCalibration`).
The on-core sum is an int32: `shift` (default 0) is the number of bits each shot's integral is
shifted right before it is added — raise it when shots × the integral would pass 2^31."""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from riscq.cal import base
from riscq.cal.base import Result
from riscq.cal.experiment import Experiment, Series
from riscq.cal.measure import Measure
from riscq.cal.sequence import Gate


@dataclass
class Estimate:
    ok: bool
    fit: object = None
    proposal: dict = field(default_factory=dict)
    fallback: bool = False
    data: dict = field(default_factory=dict)     # extra per-key plot data (sig, fringes, …)


def principal_axis(z) -> complex:
    """The unit phasor that turns the principal axis of the IQ cloud `z` onto +real."""
    d = np.ravel(z) - np.mean(z)
    return np.exp(-0.5j * np.angle(np.sum(d * d)))


def quadrature(y):
    """Averaged IQ (complex per point; `{param values: array}` for a rerun experiment) → one real
    signal: the projection onto the principal axis of every point of the experiment, all reruns
    pooled so they share it. A two-state signal lies on the line between the |0> and |1>
    centroids, so this axis carries all of it — slab instead fits I, Q and |IQ| and keeps the
    best, which has no meaning for an analysis of several curves (a V-fit, a chevron). In the
    decoder's units, oriented so the first point is on the low side of the pooled mean."""
    rows = y if isinstance(y, dict) else {None: y}
    z = np.concatenate([np.ravel(v) for v in rows.values()])
    turn = principal_axis(z)
    if np.real((z[0] - z.mean()) * turn) > 0:
        turn = -turn
    proj = {k: np.real(np.asarray(v) * turn) for k, v in rows.items()}
    return proj if isinstance(y, dict) else proj[None]


class Calibration:
    READOUTS = ("counts", "mapback", "classifier", "iqsum")

    def __init__(self, cfg, qubits, shots, prep=(), unprep=(), readout="counts", classifier=None,
                 shift=0):
        if readout not in self.READOUTS:
            raise ValueError(f"readout must be one of {self.READOUTS}, got {readout!r}")
        self.shift = int(shift)
        self.cfg, self.qubits, self.shots = cfg, base.qubits_list(qubits), int(shots)
        self.prep, self.unprep, self.readout = tuple(prep), tuple(unprep), readout
        self.classifier = classifier
        self.data, self.fit = {}, {}

    # ── hooks ──

    def axes(self, q, m) -> tuple:
        return ()

    def params(self, q, m) -> tuple:
        return ()

    def sequence(self, q, x) -> list:
        raise NotImplementedError

    def analyze(self, q, s: Series, m) -> Estimate:
        raise NotImplementedError

    def label(self) -> str:
        return f"{type(self).__name__} {self.qubits}"

    def measure(self) -> Measure:
        if self.readout == "classifier":
            clf = self.classifier if isinstance(self.classifier, dict) \
                else {q: self.classifier for q in self.qubits}
            return Measure.levels(clf, level=2)
        if self.readout == "iqsum":
            return Measure.iqsum(self.shift)
        return Measure.counts(herald=base.heralding(self.cfg))

    # ── the template ──

    def _full(self, q, x, sequence=None) -> list:
        tail = self.unprep if self.readout in ("mapback", "iqsum") else ()
        body = (self.sequence if sequence is None else sequence)(q, x)
        return [Gate(s) for s in self.prep] + list(body) + [Gate(s) for s in tail]

    def _experiment(self, m, sequence=None, params=None) -> Experiment:
        """The Experiment of this class's hooks on the build `m`. `sequence(q, x)` / `params`
        override them for a class that runs several experiments in one `run` (a ladder of
        passes, the two roles of a pair, the two circuits of an RPE)."""
        params = tuple(self.params(self.qubits[0], m) if params is None else params)
        axes = {q: tuple(self.axes(q, m)) for q in self.qubits}
        seqs = {q: self._full(q, axes[q], sequence) for q in self.qubits}
        return Experiment(self.cfg, self.qubits, seqs, axes, params, self.measure(), self.shots,
                          label=type(self).__name__)

    def _series(self, drv, sequence=None, params=None) -> dict:
        """Build + run the Experiment (the template's first half) → {key: Series}."""
        m = self.m = base.socmap(drv)
        return self._experiment(m, sequence, params).run(drv)

    def show(self, m) -> str:
        """What every core executes for this calibration on the build `m`, as text — its plan,
        one statement per line (riscq.cal.listing). Read it before running: `print(cal.show(m))`."""
        return self._experiment(m).show(m)

    def run(self, drv) -> Result:
        series = self._series(drv)
        m = self.m
        data, fit, proposal, oks = {}, {}, {}, {}
        for q in self.qubits:
            s = series[q]
            extra = {}
            if self.readout == "iqsum":
                scale = (1 << self.shift) / self.shots                  # the sums → mean IQ
                iq = {k: v * scale for k, v in s.y.items()} if isinstance(s.y, dict) else s.y * scale
                extra["iq"], s.iq, s.y = iq, iq, quadrature(iq)
            est = self.analyze(q, s, m)
            data[q] = {"x": s.x[0] if s.x else None, "y": s.y, **extra, **est.data}
            fit[q], oks[q] = est.fit, bool(est.ok)
            if est.ok:
                proposal.update(est.proposal)
        self.data, self.fit = data, fit
        return Result(all(oks.values()), data, fit, proposal, self.cfg, self.label(), oks=oks)
