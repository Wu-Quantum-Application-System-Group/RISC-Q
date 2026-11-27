"""The slab tune-up (`tune_qubits_basic_coherence_1.ipynb`): one qubit's
resonator → spectroscopy → Rabi → Ramsey → T1 → echo → single shot → [readout optimisation] →
[EF] chain as a host script over the universal classes, in the reference notebook's order and
with the three options its `qubit_tuning.tune_up_qubit` documents. `slab_qick_calib` itself is
not on disk, so this is that order on our classes, not a port of its code."""

from __future__ import annotations

import numpy as np

from riscq.cal import base
from riscq.cal.cals import (Amplitude, ReadoutCalibration, ReadoutFidelity, ReadoutOpt, Resonator,
                            Spectroscopy, T1, T2, Temperature)
from riscq.cal.process.step import step
from riscq.pulses import units


def tune_up(cfg, q, drv, first_time=None, single=False, readout=True, ef=False, snapshot_dir=None,
            verbose=False, **sizes) -> list:
    """Tune up qubit `q`. `sizes` override a stage's constructor kwargs by stage name
    (`res_spec`, `qubit_spec`, `rabi`, `ramsey`, `t1`, `echo`, `single_shot`, `readout_opt`,
    `ef_spec`, `ef_rabi`, `ef_ramsey`, `temp`). Returns the list of Results.

    - `first_time` (default: `qubit/{q}/tuned_up` is not yet set) — there is no single-shot
      readout to trust, so every coherence stage reads averaged IQ (`readout='iqsum'`); once the
      single-shot stage has passed, `tuned_up` is set and a later call scores the `res` bit.
    - `readout` — start with a hanger fit of the resonator, ± `res_spec['span']`/2 (8 MHz) around
      the stored frequency on the build's carrier grid.
    - `single` — optimise the readout amplitude / length on single-shot fidelity, then redo the
      single-shot calibration at the new point.
    - `ef` — the EF chain and the qubit temperature, each mapped back through a GE π."""
    m = base.socmap(drv)
    if first_time is None:
        first_time = not cfg.get(f"qubit/{q}/tuned_up", False)
    ro = "iqsum" if first_time else "counts"
    kw = lambda name, **d: {**d, **sizes.get(name, {})}   # noqa: E731
    results: list = []
    go = lambda cal: step(cal, drv, results, True, True, snapshot_dir, verbose)  # noqa: E731

    if readout:
        res = kw("res_spec", span=8e6)
        half = round(res.pop("span") / 2 / units.code_to_freq(1, m.params))
        freqs = float(cfg[f"readout/{q}/freq"]) + units.code_to_freq(np.arange(-half, half + 1), m.params)
        go(Resonator(cfg, q, freqs, hanger=True, **res))
    go(Spectroscopy(cfg, q, readout=ro, **kw("qubit_spec")))
    go(Amplitude(cfg, q, gate="X", derive_hpi=True, readout=ro, **kw("rabi")))
    go(T2(cfg, q, apply_freq=True, readout=ro, **kw("ramsey")))
    go(T1(cfg, q, gate="X", readout=ro, **kw("t1")))
    go(T2(cfg, q, echoes=1, readout=ro, **kw("echo")))

    def single_shot():
        rc = go(ReadoutCalibration(cfg, q, gate="X", **kw("single_shot")))
        go(ReadoutFidelity(cfg, q, gate="X", **kw("single_shot")))
        return rc.ok

    tuned = single_shot()
    if single:
        go(ReadoutOpt(cfg, q, gate="X", **kw("readout_opt")))
        tuned = single_shot()
    if tuned:
        cfg[f"qubit/{q}/tuned_up"] = True

    if ef:
        back = dict(prep=("x",), unprep=("x",), readout="iqsum" if first_time else "mapback")
        go(Spectroscopy(cfg, q, target="EF/freq", **back, **kw("ef_spec")))
        go(Amplitude(cfg, q, gate="EF/X", derive_hpi=True, **back, **kw("ef_rabi")))
        go(T2(cfg, q, gate="EF/X90", apply_freq=True, **back, **kw("ef_ramsey")))
        go(Temperature(cfg, q, **kw("temp")))
    return results
