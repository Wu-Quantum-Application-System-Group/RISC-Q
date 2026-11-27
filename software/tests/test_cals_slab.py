"""L0 gates for what the slab tune-up needs beyond the X6Y3 and multimode
processes, each on planted physics over the host-pure responder — the averaged-IQ readout that
runs before any discriminator is calibrated, the echo / CPMG T2, the EF leg of T1, the qubit
temperature, the power and chevron maps, and a transmon gate as a length-sweep target.

The rule (tests/responder.py): every `@r.answer` models the intended physics from first
principles and never asks riscq.cal what to return."""

import cmath
import math
from pathlib import Path

import numpy as np
import pytest

from riscq.cal.analysis.estimators import exp_decay
from riscq.cal.base import SEP
from riscq.cal.cals import Amplitude, Chevron, LengthRabi, Spectroscopy, T1, T2
from riscq.cal.cals.single import AmplitudeChevron, H, K_B, SpectroscopyPower, Temperature
from riscq.cal.sequence import compile_sequence
from riscq.pulses import units
from tests.cal_fixtures import F_GE, _cfg
from tests.responder import counts, iq_sum
from tests.test_cals_single import _ef_cfg, _q16
from tests.test_sequence import _axis, _phase_axis

SIM2Q = Path(__file__).resolve().parents[1] / "configs" / "sim-2q.json"

# the readout chain before any calibration: |0> and |1> are two points in the IQ plane at an
# angle nobody has measured yet (decoder units), and a shot's integral is their mixture
IQ0, IQ1 = 9e5 * cmath.exp(0.7j), 4e5 * cmath.exp(2.9j)   # the integrator's own scale


def _s(n, m):
    return units.ns(n, m.params) * 1e-9


def _iq(p1, prog):
    """The summed IQ of `shots` readouts whose excited fraction is `p1` per point."""
    z = IQ0 + (IQ1 - IQ0) * np.asarray(p1, float)
    return iq_sum(z, prog.bindings["shots"], prog.bindings["sh"])


def test_iqsum_amplitude_needs_no_discriminator(responder, socmap):
    """A Rabi sweep read as averaged IQ recovers the π amplitude with the demod phase untouched:
    the on-core sum is projected onto the line through the two (unknown) state points."""
    r = responder(SIM2Q)
    RABI = 0.9e-3                                          # rad per amplitude code

    @r.answer
    def _(progs, params):
        return {q: {"out": _iq((1 - np.cos(RABI * _q16(p, params.get(q), (("x0", "dx0"),)))) / 2, p)}
                for q, p in progs.items()}

    points = 25
    res = Amplitude(_ef_cfg(socmap), 0, gate="X", points=points, shots=200, readout="iqsum").run(r.drv)
    assert res.ok
    assert res.proposal["qubit/0/x/amp"] == pytest.approx(math.pi / RABI / units.AMP_SCALE,
                                                          abs=0.94 / (points - 1))
    assert "sh" in r.setups[0][0].bindings and r.setups[0][0].bindings["mode"] == 2      # IQSUM
    assert np.iscomplexobj(res.data[0]["iq"]) and np.isrealobj(res.data[0]["y"])
    # the projection spans the whole |0>-|1> distance (the last point is not on a pole)
    assert np.ptp(res.data[0]["y"]) == pytest.approx(abs(IQ1 - IQ0), rel=0.02)
    with pytest.raises(AssertionError, match="amplified train"):
        Amplitude(_ef_cfg(socmap), 0, gate="X", n_gates=4, readout="iqsum")


def test_iq_sums_are_unshifted_unless_asked_and_fail_loud_near_int32(responder, socmap):
    """The on-core sum takes each integral whole unless `shift` bits are asked off it; either way
    the mean IQ is the same. A sum past half the int32 range stops the run — the next one wraps."""
    from riscq.cal.cals import Resonator
    r = responder(SIM2Q)

    @r.answer
    def _(progs, params):
        return {q: {"out": _iq((1 - np.cos(0.9e-3 * _q16(p, params.get(q), (("x0", "dx0"),)))) / 2, p)}
                for q, p in progs.items()}

    def rabi(**kw):
        res = Amplitude(_ef_cfg(socmap), 0, gate="X", points=9, readout="iqsum", **kw).run(r.drv)
        return res, r.setups[-1][0].bindings["sh"]

    plain, sh = rabi(shots=200)
    assert sh == 0
    shifted, sh = rabi(shots=200, shift=3)
    assert sh == 3 and np.allclose(shifted.data[0]["iq"], plain.data[0]["iq"], rtol=1e-4)
    with pytest.raises(OverflowError, match="shift"):        # 2000 shots of a 9e5 integral: 1.8e9
        rabi(shots=2000)
    assert rabi(shots=2000, shift=4)[0].ok
    Resonator(_cfg(socmap), 0, units.code_to_freq(np.arange(500, 541, 5), socmap.params), shots=64).run(r.drv)
    assert r.setups[-1][0].bindings["sh"] == 0


def test_t1_ef_leg_prepares_f_and_writes_ef_t1(responder, socmap):
    m = socmap
    r = responder(SIM2Q)
    tau = 150.0                                            # batches

    @r.answer
    def _(progs, params):
        return {q: {"out": _iq(np.exp(-(_axis(p, params.get(q), (("x0", "dx0"),)) + SEP) / tau), p)}
                for q, p in progs.items()}

    cal = T1(_ef_cfg(m), 0, gate="EF/X", points=12, shots=200, unprep=("x",), readout="iqsum")
    res = cal.run(r.drv)
    assert res.ok and set(res.proposal) == {"qubit/0/EF/T1"}
    assert res.proposal["qubit/0/EF/T1"] == pytest.approx(tau / m.params.dsp_freq_hz, rel=0.02)
    ax = cal.axes(0, m)
    comp = compile_sequence(cal.cfg, 0, cal._full(0, ax), m, ax, ())
    assert [row.key for row in comp.rows] == ["x", "EF/x", "x"]      # GE π · EF π · wait · map back


def test_an_unoriented_decay_must_stand_out_of_its_scatter(socmap):
    """A quadrature has no |0>/|1> side, so T1 on averaged IQ accepts a rise as well as a fall —
    but not a trace with no decay in it."""
    x = np.arange(8, 400, 30.0)
    noise = np.random.default_rng(3).normal(0, 1.0, x.size)
    rise = -5 * np.exp(-x / 150)
    assert exp_decay(x, rise + 0.05 * noise, socmap, "t1", signed=False).ok
    assert not exp_decay(x, rise + 0.05 * noise, socmap, "t1").ok          # a population must fall
    assert not exp_decay(x, noise, socmap, "t1", signed=False).ok


def test_t2_retune_subtracts_the_detuning_the_frame_applied(responder, socmap):
    """The request is 200.4 frequency codes; the virtual-Z ramp is a whole 200. With the carrier
    15 codes above the qubit the fringe runs at 215, and the re-tune is 200 − 215, not 200.4 − 215."""
    m = socmap
    r = responder(SIM2Q)

    @r.answer
    def _(progs, params):
        out = {}
        for q, p in progs.items():
            waits = _axis(p, params.get(q), (("x0", "dx0"),))
            phi = _phase_axis(p, params[q], (("x1", "dx1"),)) + \
                2 * math.pi * units.code_to_freq(15, m.params) * units.ns(waits, m.params) * 1e-9
            out[q] = {"out": counts(0.5 + 0.5 * np.exp(-waits / 3000.0) * np.cos(phi), p.bindings["shots"])}
        return out

    res = T2(_cfg(m, F_GE), 0, detune=units.code_to_freq(200.4, m.params), points=24, t0=_s(8, m),
             dt=_s(8, m), shots=4000, apply_freq=True).run(r.drv)
    assert res.ok
    assert res.proposal["qubit/0/freq"] == pytest.approx(F_GE - units.code_to_freq(15, m.params),
                                                         abs=units.code_to_freq(0.15, m.params))


def test_t2_echo_writes_t2e_and_cpmg_turns_the_pi(responder, socmap):
    m = socmap
    r = responder(SIM2Q)
    tau = 400.0                                            # batches of TOTAL wait

    @r.answer
    def _(progs, params):
        out = {}
        for q, p in progs.items():
            total = 2 * _axis(p, params.get(q), (("x0", "dx0"),))        # one echo: two idles
            phi = _phase_axis(p, params[q], (("x1", "dx1"),))
            out[q] = {"out": counts(0.5 + 0.5 * np.exp(-total / tau) * np.cos(phi), p.bindings["shots"])}
        return out

    cfg = _cfg(m, F_GE)
    res = T2(cfg, 0, detune=units.code_to_freq(200, m.params), points=24, t0=_s(16, m), dt=_s(32, m),
             shots=400, echoes=1).run(r.drv)
    assert res.ok and set(res.proposal) == {"qubit/0/T2e"}
    assert res.proposal["qubit/0/T2e"] == pytest.approx(tau / m.params.dsp_freq_hz, rel=0.05)

    def frame_ops(cpmg):
        cal = T2(cfg, 0, points=5, t0=_s(16, m), dt=_s(32, m), echoes=3, cpmg=cpmg)
        ax = cal.axes(0, m)
        return [op for op in compile_sequence(cfg, 0, cal.sequence(0, ax), m, ax, ()).ops if op[0] == "rz"]

    assert len(frame_ops(False)) == 1                      # CP: only the detuning's virtual-Z
    assert len(frame_ops(True)) == 1 + 2 * 3               # CPMG: a quarter-turn bracket per π


def test_temperature_is_the_ef_contrast_ratio(responder, socmap):
    """Planted: p_e/p_g = 0.08. With the GE π the ground population does the EF Rabi, without it
    the thermal one does — the same g↔f line, 0.08× the size, on a different constant level."""
    r = responder(SIM2Q)
    RABI, ratio = 1.1e-3, 0.08
    span = 6e5 * cmath.exp(1.9j)                           # the g → f displacement in IQ

    @r.answer
    def _(progs, params):
        out = {}
        for q, p in progs.items():
            osc = (1 - np.cos(RABI * _q16(p, params[q], (("x0", "dx0"),)))) / 2
            with_pi = int(params[q]["r0"])
            z = (IQ0 if with_pi else IQ1) + (1.0 if with_pi else ratio) * span * osc
            out[q] = {"out": iq_sum(z, p.bindings["shots"], p.bindings["sh"])}
        return out

    cfg = _ef_cfg(socmap)
    res = Temperature(cfg, 0, points=25, shots=256).run(r.drv)
    assert res.ok
    assert res.proposal["qubit/0/pop"] == pytest.approx(ratio, rel=0.02)
    assert res.proposal["qubit/0/temp"] == pytest.approx(
        H * F_GE / (K_B * math.log(1 / ratio)), rel=0.02)


def test_spectroscopy_long_probe_fold_and_linewidth(responder, socmap):
    m = socmap
    cfg = _cfg(m, F_GE)
    long = Spectroscopy(cfg, 0, span=8e6, points=5, probe=(0.02, _s(3000, m)))   # > one 1024-line slot
    long.m = m
    ax = long.axes(0, m)
    rows = compile_sequence(cfg, 0, long._full(0, ax), m, ax, ()).rows
    assert [row.key.rsplit("/", 1)[1] for row in rows] == ["up"] + ["body"] * 6 + ["down"]
    assert sum(row.dur for row in rows).const == 3004      # 2 + 6 × 500 + 2: the flat rounds up
    with pytest.raises(ValueError, match="fold"):          # 50 MHz ± 60 MHz runs through DC
        Spectroscopy(cfg, 0, span=120e6).axes(0, m)

    r = responder(SIM2Q)
    hwhm = 0.4e6

    @r.answer
    def _(progs, params):
        out = {}
        for q, p in progs.items():
            f = units.code_to_freq(_q16(p, params.get(q), (("x0", "dx0"),)), m.params)
            out[q] = {"out": counts(0.05 + 0.8 / (1 + ((f - F_GE - 1e6) / hwhm) ** 2), p.bindings["shots"])}
        return out

    res = Spectroscopy(cfg, 0, span=8e6, points=41, probe=(0.02, _s(64, m)), shots=200).run(r.drv)
    assert res.proposal["qubit/0/kappa"] == pytest.approx(2 * hwhm, rel=0.05)
    amps = (0.01, 0.02, 0.04)
    power = SpectroscopyPower(cfg, 0, amps, dur=_s(64, m), span=8e6, points=41, shots=200).run(r.drv)
    assert power.data[0]["y"].shape == (len(amps), 41) and power.proposal == {}
    assert len(r.setups) == 1 + len(amps)                  # one compile per probe amplitude


def test_amplitude_chevron_rows_are_the_detuned_rabi(responder, socmap):
    """Generalised Rabi: at detuning Δ the oscillation is faster and shallower, so the row at the
    gate's own carrier has the largest contrast."""
    m = socmap
    r = responder(SIM2Q)
    RABI = 0.3e-3                                          # rad per amp code, on resonance
    c0 = units._freq_code(F_GE, m.params)

    @r.answer
    def _(progs, params):
        out = {}
        for q, p in progs.items():
            om = RABI * _q16(p, params[q], (("x0", "dx0"),))
            det = 0.5 * ((int(params[q]["r0"]) >> 16) - c0)        # rad per detuning code (planted)
            w = np.hypot(om, det)
            out[q] = {"out": counts((om / w) ** 2 * (1 - np.cos(w)) / 2, p.bindings["shots"])}
        return out

    res = AmplitudeChevron(_ef_cfg(m), 0, gate="X", span=units.code_to_freq(40, m.params), points=9,
                           amp_points=15, shots=400).run(r.drv)
    rows = res.data[0]["y"]
    assert rows.shape == (9, 15) and res.proposal == {} and len(r.setups) == 1
    assert int(np.argmax(np.ptp(rows, axis=1))) == 4                 # the centre row = on resonance
    assert res.data[0]["freqs"][4] == pytest.approx(F_GE)


def test_length_sweeps_of_a_transmon_gate_play_a_square_pulse(responder, socmap):
    """`LengthRabi` / `Chevron` on the qubit's own `x`: a square pulse of the gate's amplitude,
    proposing the π and π/2 times as `x/dur` and `x90/dur`."""
    m = socmap
    r = responder(SIM2Q)
    period = 96.0

    @r.answer
    def _(progs, params):
        out = {}
        for q, p in progs.items():
            x = _axis(p, params.get(q), (("x0", "dx0"),))
            det = 0.0
            if "r0" in (params.get(q) or {}):
                det = 0.02 * ((int(params[q]["r0"]) >> 16) - units._freq_code(F_GE, m.params))
            om = math.hypot(2 * math.pi / period, det)
            out[q] = {"out": counts((2 * math.pi / period / om) ** 2 * (1 - np.cos(om * x)) / 2,
                                    p.bindings["shots"])}
        return out

    cfg = _ef_cfg(m)
    cal = LengthRabi(cfg, 0, "x", durs=(_s(8, m), _s(120, m), 29), shots=400, readout="counts")
    res = cal.run(r.drv)
    assert res.ok and set(res.proposal) == {"qubit/0/x/dur", "qubit/0/x90/dur"}
    assert res.proposal["qubit/0/x/dur"] == pytest.approx(_s(48, m), rel=0.05)
    assert res.proposal["qubit/0/x90/dur"] == pytest.approx(_s(24, m), rel=0.1)
    probe = cal._play
    assert probe.amp == 0.9 and np.all(probe.env == probe.env[0])
    assert len(probe.env) == int(cal.axes(0, m)[0].codes.max()) * 4      # the sweep's longest point
    res = Chevron(cfg, 0, "x", span=units.code_to_freq(40, m.params), points=9,
                  durs=(_s(8, m), _s(150, m), 36), shots=400, readout="counts").run(r.drv)
    assert res.ok and set(res.proposal) == {"qubit/0/freq", "qubit/0/x/dur", "qubit/0/x90/dur"}
    assert res.proposal["qubit/0/freq"] == pytest.approx(F_GE, abs=units.code_to_freq(6, m.params))


def test_tune_up_follows_the_reference_order_and_gates_on_tuned_up(responder, socmap):
    """The process over a flat answer (nothing about physics — the stages are tested above): the
    notebook's stage order, averaged IQ while the qubit is not tuned up, the `res` bit after."""
    from riscq.cal.process.slab import tune_up
    m = socmap
    r = responder(SIM2Q)
    r.answer(lambda progs, params: {q: {"out": np.zeros(p.arrays["out"], dtype=np.int64)}
                                    for q, p in progs.items()})
    small = dict(res_spec=dict(span=units.code_to_freq(8, m.params), shots=4),
                 qubit_spec=dict(span=2e6, points=5, probe=(0.02, _s(32, m)), shots=4),
                 rabi=dict(points=5, shots=4), ramsey=dict(points=5, shots=4), t1=dict(points=5, shots=4),
                 echo=dict(points=5, shots=4), single_shot=dict(shots=4),
                 readout_opt=dict(amps=(0.1, 0.3, 3), durs=(_s(40, m),), shots=4),
                 ef_spec=dict(span=2e6, points=5, probe=(0.02, _s(32, m)), shots=4),
                 ef_rabi=dict(points=5, shots=4), ef_ramsey=dict(points=5, shots=4),
                 temp=dict(points=5, shots=4))
    cfg = _ef_cfg(m)
    results = tune_up(cfg, 0, r.drv, single=True, ef=True, **small)
    assert [res.label.split()[0] for res in results] == [
        "Resonator", "Spectroscopy", "Amplitude", "T2", "T1", "T2", "ReadoutCalibration",
        "ReadoutFidelity", "ReadoutOpt", "ReadoutCalibration", "ReadoutFidelity",
        "Spectroscopy", "Amplitude", "T2", "Temperature"]
    modes = [setup[0].bindings["mode"] for setup in r.setups]
    assert modes[1:6] == [2] * 5 and "qubit/0/tuned_up" not in cfg      # IQSUM: nothing to trust yet
    r.setups.clear()
    cfg["qubit/0/tuned_up"] = True
    tune_up(cfg, 0, r.drv, readout=False, **small)
    assert [setup[0].bindings["mode"] for setup in r.setups][:5] == [0] * 5   # COUNTS: the res bit

