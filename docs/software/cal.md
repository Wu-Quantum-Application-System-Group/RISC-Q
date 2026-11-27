# `riscq.cal` — the calibration library

One library for the autocalibration processes the project supports — the qcal/QubiC X6Y3 process,
the QICK multimode process and the slab single-qubit tune-up — on **one batched kernel** and a
**host sequence compiler**.

## What a calibration is

Every calibration is `reset · prep · swept block · unprep · MEAS`, run as a batched sweep on a fixed
grid period: the on-core kernel walks `npts × shots` readouts, the host reruns it over the runtime
parameters, and the class fits the decoded populations and proposes Config writes. The pieces:

| Layer | Module | What it holds |
|---|---|---|
| gates | `gates.py` | a gate spec (`'x90'`, `'EF/x'`, `'qubit/<j>/x90'`, `'mode/M1/pi'`, `'transition/f0-g1/pi'`, a literal `Pulse`/`FlatTop` with a `line`) → the calibrated baseband pulse on its channel, carrier, virtual-Z pair; `Tables` groups a core's slots |
| sequence | `sequence.py` | the elements (`Gate`, `Rz`, `Idle`, `Train`, `Repeat`, `Cond`, `Par`, `Meas`, `ActiveReset`) and the compiler that applies the ten timing rules (R1–R10 in its docstring); `lower` turns the result into ONE `Plan` per core — the program as data, one `Op` per statement: the init, the per-point writes, the shot, the readout |
| axes | `axes.py` | `Axis` (an on-core affine sweep: amp / freq / dur / wait / phase, exact host mirror of the realized codes), `Param` (a runtime int the host rewrites per rerun), `Lin` (affine arithmetic over both) |
| measure | `measure.py` | `Measure.counts / raw / levels / iqsum` — the result mode, the readout slots, the decode; `reads` for pair experiments |
| kernel | `batched.py` | `k_batched`, the one entry `@kernel` — the grid, the two axes `a`/`b`, the params `r0..r3`, the modes COUNTS / RAW / IQSUM / NONE, the herald — and the kernels it calls: `seq_point`, `seq_shot` / `block` (one line per kind of op), `seq_meas`, `lin`, and `record`, which takes a shot's result in the mode; nothing in the library writes C |
| listing | `listing.py` | a plan as text, one statement per line — what `cal.show(m)` prints |
| runner | `experiment.py` | `Experiment`: `build(m)` the plans per key (one period per key), `compile` + `rq.setup`, a rerun per point of the Params' product, decode per reading core; `show(m)` prints the plans |
| base | `calibration.py` | `Calibration` (hooks `axes / params / sequence / analyze / measure`, `readout='counts'|'mapback'|'classifier'|'iqsum'`, `prep/unprep`) and `Estimate`; `Result` is `base.Result` (unchanged contract: `ok/oks/data/fit/proposal/apply/plot`) |
| classes | `cals/single.py`, `cals/readout.py`, `cals/multimode.py`, `cals/twoqubit.py`, `cals/rpe.py` | the calibrations (≤ ~30 lines each; RPE/CZ ≤ 60) |
| analysis | `fits.py`, `analysis/estimators.py`, `analysis/classifier.py`, `analysis/rpe.py`, `analysis/drag.py` | curve fits, the estimators the classes share, the GMM readout classifier, the RPE ladders, fast-DRAG |
| config | `config.py`, `cz.py`, `adapters/multimode.py`, `adapters/slab.py` | the slash-path `Config` (+ `from_qcal / save_qcal / snapshot`), the pair's `two_qubit/(i, j)/CZ` resolvers, the QICK multimode and the slab YAML adapters |
| processes | `process/x6y3.py`, `process/multimode.py`, `process/slab.py`, `process/step.py` | the host scripts (order, gating, snapshot + apply per step) |
| co-sim | `riscq.sim.models` | `TwoLevelModel`, `ThreeLevelModel`, `TwoQubitModel`, `CavityModel` (transmon ⊗ M ⊗ S on the gate / f0g1 / flux lines) |

## Writing a calibration

```python
class LengthRabi(Calibration):
    def __init__(self, cfg, qubits, gate, durs=(20e-9, 2e-6, 100), shots=64, **kw):
        kw.setdefault("readout", "mapback")          # the un-prep gates are appended before MEAS
        super().__init__(cfg, qubits, shots, **kw)
        self.gate, self.durs = gate, durs

    def axes(self, q, m):                            # the on-core sweep(s): at most two
        lo, hi, n = self.durs
        return (Axis.dur(lo, hi, int(n), m),)

    def sequence(self, q, x):                        # the swept block, x = the axes
        return [Gate(self.gate, dur=x[0])]

    def analyze(self, q, s, m) -> Estimate:          # s.x / s.codes / s.y (or {param values: y})
        return length_rabi(np.asarray(s.codes[0], float), s.y, m, "mode/M1/pi", "mode/M1/hpi")
```

- `params(q, m)` returns the runtime `Param`s; the runner reruns the one image over their cartesian
  product and `s.y` becomes `{values: array}`. A `Cond(param, body)` plays its body when the param
  is nonzero (a prep branch); a `Repeat(param, body)` / `Train(gate, param)` is a runtime loop.
- A pair calibration subclasses `PairCalibration` (`cals/twoqubit.py`): its key is the pair, its
  gates are absolute (`qubit/<j>/x90`), its `Measure.reads` lists the members that read out, and
  the CZ is the sub-sequence `cz()` builds from the pair's pulse list (coupler form: the coupler
  line's tone; drive form: a `Par` of the two lines' tones; an EF-sandwich pair wraps the train in
  the shelf's EF X).
- Several experiments in one `run` (a ladder of passes, two roles, two circuits): call
  `self._series(drv, sequence=..., params=...)` per experiment (`CZAmplitude`, `LocalPhases`,
  `RPEPhase`, `CZRPE`).

## The readout a calibration scores

`readout=` picks what a point's shots become:

| `readout` | Measure | `s.y` | Needs |
|---|---|---|---|
| `'counts'` (default) | the hardware `res` bit, counted on-core | P(\|1⟩) | a calibrated demod phase (`ReadoutCalibration`) |
| `'mapback'` | counts, with the `unprep` gates appended | P(\|1⟩) after the map-back | the same |
| `'classifier'` | raw IQ per shot, a `ClassifierN` on the host | P(level) | a trained classifier |
| `'iqsum'` | the IQ summed on-core per point | one real quadrature, in decoder units | **nothing** |

`'iqsum'` is what runs before the single-shot readout exists (the slab tune-up's order:
spectroscopy → Rabi → Ramsey → T1, then the histogram). The mean IQ of every point of the
experiment — all reruns pooled — is projected onto its principal axis (`calibration.quadrature`):
a two-state signal lies on the line between the two state points, so that axis carries all of it.
The raw complex means stay in `data[q]["iq"]`. The on-core sum is an int32 and takes each
shot's integral whole; `shift=n` (default 0, also on `Resonator` and `Temperature`) takes `n` bits
off each integral first, for a run whose shots × integral would pass 2^31 — a sum within a factor
of two of that range stops the run with an `OverflowError` instead of wrapping. The quadrature has no \|0⟩/\|1⟩ orientation, so an
analysis that needs one refuses (`Amplitude(n_gates > 1)`) or relaxes its sign guard to a
signal-over-scatter one (`T1`); `unprep` gates are appended as for `'mapback'`. Once three levels
are populated the points leave the line — keep an EF delay sweep inside the decay time.

## The slab tune-up

What the slab QICK tune-up notebook (`tune_qubits_basic_coherence_1.ipynb`) needs beyond the two processes above, one class or
option per reference experiment:

| Reference (slab) | Here | Proposes |
|---|---|---|
| `ToFCalibrationExperiment` | `ToF` — the readout drive alone, the raw trace (`robs`) per fire, mixed down on the host | `readout/{q}/demod/delay` |
| `ResSpec` + hanger fit | `Resonator(hanger=True)` — `fits.fit_hanger` | `readout/{q}/{freq, kappa, qi, qe}` |
| `ResSpecPower` | `Punchout` | `readout/{q}/lamb` |
| `QubitSpec` / `QubitSpecPower` | `Spectroscopy` (a probe longer than one slot is a flat-top) / `SpectroscopyPower` | `qubit/{q}/{freq, kappa}` / — |
| `RabiExperiment` / `RabiChevronExperiment` | `Amplitude(derive_hpi=True)` / `AmplitudeChevron` | `x/amp`, `x90/amp` / — |
| `RabiExperiment(sweep='length')` + chevron | `LengthRabi('x')` / `Chevron('x')` — a square pulse at the gate's amplitude | `x/dur`, `x90/dur` (a square pulse's) |
| `T2Experiment` ramsey / echo / cpmg | `T2(apply_freq=True)` / `T2(echoes=1)` / `T2(echoes=n, cpmg=True)` | `T2` + `freq` / `T2e` |
| `T1Experiment`, EF T1 | `T1(gate='X')` / `T1(gate='EF/X', unprep=('x',))` | `T1` / `EF/T1` |
| `HistogramExperiment` | `ReadoutCalibration` + `ReadoutFidelity` | `demod/phase`, `fidelity` |
| `SingleShotOptExperiment` | `ReadoutOpt` — amplitude on-core × length × frequency offset, each point its own classifier | `readout/{q}/{amp, dur, demod/dur, freq}` |
| `measure_temp` | `Temperature` — the EF Rabi contrast with and without the GE π | `qubit/{q}/{pop, temp}` |

`adapters/slab.py` (`from_slab` / `save_slab`) maps the slab YAML's per-qubit lists (MHz, µs,
degrees, gains) into the Config and back; `process/slab.py` (`tune_up`) is the reference's order as
a script, on averaged IQ until the single-shot stage has passed and set `qubit/{q}/tuned_up`.
The notebooks are `lab/tune_qubits_victor_cosim.ipynb` (executed, planted model) and
`lab/tune_qubits_victor.ipynb` (the board, over `RemoteDriver`).

Two limits of the build carry into every number: a carrier is a 16-bit code at the DAC rate
(122 kHz steps at 8 GS/s, so a Ramsey detuning is a whole step and `f_ge` is realized to ± 61 kHz),
and the on-chip discriminator is the sign of the integral — a threshold fixed at zero, which a
demod phase can only serve when the two states' responses are mirror images.

## Reading what a calibration plays

`print(cal.show(m))` — with the build's `SocMap` and nothing else — prints, for every core, the
program the calibration runs there: the plan of `sequence.lower`, one statement per line, with
channel and gate names (`play(gate, x90, t_ro-a-16)`), a legend for the swept symbols (`a`, `b`,
`r0..r3`) and the heading's grid (points × shots, the period, the result mode). The plan is the
program as data — `riscq.cal.batched` writes one statement per op — so the listing is what the
core executes, not a description of it.

## The timing rules the compiler owns

The compiler's docstring (`sequence.py`) states R1–R10. The ones a class author feels: a sequence
is end-anchored at `t_ro − SEP`; lines are sequential unless in a `Par` (end-aligned); a channel
that plays two carriers retunes with a `LEAD` gap (the phasor regen); a straight-line run pushes as
many plays as the timed queue holds (the build's `queue_depth`, 32) and paces the rest with an
in-stream hold (`hold_puts_until`, which delays the puts and not the CPU) that must release
`HOLD_LEAD` before its play — a play whose hold would not gets an idle gap, as does one that
follows the previous play faster than the core can push it (`PUSH`, 10 batches a play: four 4-batch
gates run back to back, gates of 10 batches or more at any count); a runtime loop keeps
`TRAIN_AHEAD` (4) plays ahead and is placed on the `TRAIN_STEP` grid (16 batches); a herald read is
placed `LEAD + POST_MARGIN` before the sequence; flat-top
slots hold ≥ 2 batches; one frame per (channel, carrier) with the virtual-Z bracket; ONE grid period
per experiment, sized at the sweep's worst case — and a point whose on-core axis makes the sequence
shorter (a T1 or Ramsey delay) gives the unused batches back, in multiples of 8 (the plan's `slack`), so
the idle head is the same at every point and a delay sweep does not wait for its longest delay at
every point; Params stay at their worst case, so the reruns of a ladder share one period. The
findings behind those rules — the late-fire gotcha, the II=2 pop, the cross-core grid skew — are in
[docs/soc/SOC_TIPS.md](../soc/SOC_TIPS.md) §5 / §9.4.

## Verification

- **L0, host-pure** (`tests/test_sequence.py`, `tests/test_cals_*.py`): the timing tables and the
  per-core plans against the rules; every class on the `Responder` against planted physics (`tests/responder.py`'s
  rule: the answer models the intended physics from first principles).
- **L2, exact populations on the co-sim** (`tests/test_multimode_cosim.py`, `tests/test_cal.py`,
  `tests/test_slab_cosim.py`): one shot, `drv.sim.set_model(...)`, `drv.sim.model_state()` — the
  pattern of record. A soft model's on-core IQ sum is exact from one shot too.
- **Dry run of a hardware notebook** (`tests/test_notebook_victor.py`): every code cell executed
  against the real build's map with only the board replaced, so a sweep that does not fit the
  build fails on the host.
- **L1, signal parity** (retired): while this library replaced the kernel-per-class code, every class
  emitted the same DAC windows as the code it replaced, bit-exact per shot; the parity tests went
  with that code.

Run the host suite from `software/` with `python3 -m pytest tests -q -m "not cosim"`; the co-sim
gates with `--cosim` against the `sim-2q` / `sim-2q1c` / `sim-mm` / `sim-victor` builds in
`software/build/`.
