"""L2 gates of the slab tune-up on the co-simulated `sim-victor` build (the victor-1q channel
list: gate on DAC 0, readout drive on DAC 3, demod on ADC 5): the averaged-IQ readout, the
square-pulse length sweep and the time of flight against the real RTL, each from ONE shot — the
soft model's readout tone is `readout_amp·⟨σz⟩`, so one on-core IQ sum is an exact measurement."""

import math

import pytest

from riscq.cal.axes import Param
from riscq.cal.base import GATE_ENV, batches, gate_sigma
from riscq.cal.cals import Amplitude, LengthRabi, ToF
from riscq.cal.experiment import Experiment
from riscq.cal.measure import Measure
from riscq.cal.sequence import Meas
from riscq.pulses import Pulse, envelopes, units
from tests.cal_fixtures import F_GE, _cfg, _s

pytestmark = pytest.mark.cosim

T1 = 80                      # batches: the model's own reset, so the relax head can be 5·T1
PI_AMP = 0.4                 # planted π amplitude of the 4-batch square `x`


def _victor_cfg(m):
    c = _cfg(m, F_GE, relax=5 * T1)
    c["qubit/0/x/amp"] = 0.9
    return c


def _soft(m, rabi):
    return dict(kind="twolevel", core=0, rabi_rad_per_amp=rabi, readout_code=2048,
                readout_amp=14000.0, f_ge=F_GE, t1=T1, t2=T1)   # coherences die with the reset too


def test_iqsum_amplitude_is_exact_from_one_shot(cosim_victor):
    """The Rabi sweep read as an on-core IQ sum, one shot a point and no discriminator: the π
    amplitude is where the planted rate turns the drive integral into π."""
    drv, m = cosim_victor
    code = units._amp_code(PI_AMP)
    rabi = math.pi / gate_sigma(m, Pulse(GATE_ENV, 1.0, F_GE), F_GE, code)
    drv.sim.set_model(_soft(m, rabi))
    res = Amplitude(_victor_cfg(m), 0, gate="X", amp_span=(0.05, 0.95), points=11, shots=1,
                    readout="iqsum").run(drv)
    assert res.ok
    assert res.proposal["qubit/0/x/amp"] == pytest.approx(PI_AMP, abs=0.01)


def test_length_rabi_of_the_qubit_gate_is_a_square_pulse(cosim_victor):
    """`LengthRabi` on `x` plays a square pulse at the gate's amplitude and sweeps its length:
    the planted rate makes 16 batches a π."""
    drv, m = cosim_victor
    cfg = _victor_cfg(m)
    per_batch = gate_sigma(m, Pulse(envelopes.square(4), 1.0, F_GE), F_GE, units._amp_code(0.9))
    drv.sim.set_model(_soft(m, math.pi / (16 * per_batch)))
    res = LengthRabi(cfg, 0, "x", durs=(_s(2, m), _s(42, m), 9), shots=1, readout="iqsum").run(drv)
    assert res.ok
    assert res.proposal["qubit/0/x/dur"] == pytest.approx(_s(16, m), abs=_s(1, m))


@pytest.mark.batch_cap(30_000)
def test_tof_delay_is_where_the_window_overlaps_the_returning_tone(cosim_victor):
    """The readout DAC looped into the demod ADC 20 batches late. A window as long as the drive
    collects the most signal when it opens exactly as the tone arrives: the delay ToF reads off
    the trace's edge beats the same window opened six batches earlier or later, and sits past
    the loop's own 20 batches by the DAC and ADC pipelines.

    Batch floor: two programs — the flight measurement and the overlap check that judges it —
    so two image loads (~10k batches each) before either plays."""
    drv, m = cosim_victor
    cfg = _cfg(m, F_GE, relax=40, dur=32, drive=32)
    drv.sim.set_model(dict(kind="loopback", src=m.ro_dac(0), dst=m.adc_of(0), delay=20, gain=0.5))
    res = ToF(cfg, 0, dur=_s(64, m), rounds=1).run(drv)
    assert res.ok
    found = batches(res.proposal["readout/0/demod/delay"], m)
    assert 20 < found <= 20 + m.dac_pipe(0) + m.params.adc_pipe
    knob = Param("delay", (found - 6, found, found + 6))
    series = Experiment(cfg, [0], {0: []}, {0: ()}, (knob,), Measure.iqsum(0, meas=Meas(delay=knob)),
                        1, label="overlap").run(drv)
    mag = [abs(series[0].y[(d,)][0]) for d in knob.values]
    assert mag[1] > mag[0] and mag[1] > mag[2]
