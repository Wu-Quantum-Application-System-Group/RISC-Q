"""The slab_qick_calib YAML adapter: qubit 0 of the config of record
loads in physical units, an uncalibrated load → save is value-identical, a calibrated one changes
only the fields a calibration wrote, and the gate envelopes it names resolve."""

import math
from pathlib import Path

import numpy as np
import pytest
import yaml

from riscq.cal.adapters.slab import from_slab, save_slab
from riscq.cal.gates import resolve
from riscq.map import SocMap, SocParams
from riscq.pulses import envelopes

ROOT = Path(__file__).resolve().parents[2]
SLAB = ROOT / "lab" / "qec_test_coherence.yml"
VICTOR = ROOT / "software" / "configs" / "victor-1q.json"


def test_from_slab_loads_qubit_0_in_physical_units():
    cfg = from_slab(SLAB)
    assert cfg["qubit/0/freq"] == pytest.approx(3121.3437e6)
    assert cfg["qubit/0/EF/freq"] == pytest.approx(2000e6)
    assert (cfg["qubit/0/T1"], cfg["qubit/0/T2"], cfg["qubit/0/T2e"]) == \
        pytest.approx((800e-6, 63.17e-6, 101.53e-6))
    # pi_ge: a gauss of sigma 46 ns x sigma_inc 4 = 184 ns, i.e. truncated at +-2 sigma
    x = cfg["qubit/0/x"]
    assert (x["env"], x["amp"], x["kwargs"]) == ("gaussian", 0.8, {"sigmas": 2.0})
    assert x["dur"] == pytest.approx(184e-9)
    assert cfg["qubit/0/x90/amp"] == pytest.approx(0.4) and cfg["qubit/0/x90/dur"] == x["dur"]
    # pi_ef is a `const` pulse with no length key: square, sigma long
    assert cfg["qubit/0/EF/x/env"] == "square" and cfg["qubit/0/EF/x/dur"] == pytest.approx(0.6e-6)
    assert cfg["readout/0/freq"] == pytest.approx(6614.8215e6)
    assert cfg["readout/0/amp"] == 0.101
    assert cfg["readout/0/fidelity"] == pytest.approx((0.3574 + 1) / 2)     # contrast → mean
    assert cfg["readout/0/dur"] == cfg["readout/0/demod/dur"] == pytest.approx(1.2e-6)
    assert cfg["readout/0/demod/delay"] == pytest.approx(0.5832e-6)
    assert cfg["readout/0/demod/phase"] == pytest.approx(math.radians(-79.8875))
    assert cfg["readout/0/kappa"] == pytest.approx(0.4954e6)
    assert (cfg["readout/0/qi"], cfg["readout/0/qe"]) == pytest.approx((3582518.0, 13403.0))
    assert cfg["reset/relax"] == pytest.approx(900e-6)


def test_save_slab_round_trip(tmp_path):
    src = yaml.safe_load(SLAB.read_text())
    cfg = from_slab(SLAB)
    save_slab(cfg, tmp_path / "same.yml")
    assert yaml.safe_load((tmp_path / "same.yml").read_text()) == src

    cfg["qubit/0/freq"] = 3121.89e6
    cfg["qubit/0/x/amp"] = 0.5
    cfg["qubit/0/temp"], cfg["qubit/0/pop"] = 0.0625, 0.09
    cfg["readout/0/demod/phase"] = math.radians(12.5)
    cfg["readout/0/qe"] = 14000.0
    save_slab(cfg, tmp_path / "cal.yml")
    out = yaml.safe_load((tmp_path / "cal.yml").read_text())
    qb, ro = out["device"]["qubit"], out["device"]["readout"]
    assert qb["f_ge"] == [3121.89] + src["device"]["qubit"]["f_ge"][1:]      # only qubit 0 moves
    assert qb["pulses"]["pi_ge"]["gain"][0] == 0.5 and qb["temp"][0] == 62.5 and qb["pop"][0] == 0.09
    assert ro["phase"][0] == 12.5 and ro["qe"][0] == 1.4
    for key in ("threshold", "sigma", "tm", "trig_offset", "reps"):          # carried opaquely
        assert ro[key] == src["device"]["readout"][key]
    assert out["hw"] == src["hw"]
    with pytest.raises(RuntimeError, match="from_slab"):
        save_slab(cfg.copy(), tmp_path / "x.yml")


def test_the_slab_gate_envelopes_resolve():
    """`gaussian` is an envelope name the Config may carry (the multimode adapter emits it too)."""
    m = SocMap(SocParams.load(VICTOR))
    cfg = from_slab(SLAB)
    g = resolve(cfg, 0, "x", m)
    assert g.dur == 92 and g.carrier_hz == pytest.approx(3121.3437e6)        # 184 ns of 2 ns batches
    assert np.array_equal(g.pulse.env, envelopes.gaussian(92 * 4, 2.0))
    assert np.array_equal(envelopes.build("drag", 64, 2e9, sigmas=2.0, alpha=0.5),
                          envelopes.drag(64, 2.0, 0.5))
