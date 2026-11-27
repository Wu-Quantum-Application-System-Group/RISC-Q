"""The slab_qick_calib station YAML → Config: `device.qubit` /
`device.readout` hold one list per field, indexed by qubit, in MHz / µs / degrees with gains
normalized to the generator's full scale. `from_slab` converts qubit `q` once into physical
units; `save_slab` writes the calibrated fields back into a copy of the same tree, leaving
everything else untouched. Fields with no image on riscq (`threshold`, `sigma`, `tm`, `reps`,
`trig_offset` — QICK's ADC trigger; ours is `demod/delay`, which only seeds from it) are carried
opaquely. slab's readout `fidelity` is the histogram contrast P(0|0) + P(1|1) − 1; ours is the
mean of the two, ½[P(0|0) + P(1|1)], so the two differ by `2F − 1`.

A gain is a fraction of QICK's full scale and an `amp` a fraction of ours, through different
converters and RF chains: the map is the identity only as a starting point, and the amplitude
calibrations re-find every one of them."""

from __future__ import annotations

import copy
import math

import yaml

from riscq.cal.config import Config

MHZ, US = 1e6, 1e-6
Q_UNIT = 1e4                # slab stores the resonator's Qi / Qe in units of 10^4
GATES = (("x", "pi_ge"), ("EF/x", "pi_ef"))


def _gate(p: dict, q: int) -> dict:
    """One slab pulse → our gate entry. QICK's `gauss` is `sigma_inc`·σ long (truncated at
    ±sigma_inc/2); a `const` pulse is square, `length` long (σ when the file has no length)."""
    sigma, inc = float(p["sigma"][q]) * US, float(p["sigma_inc"][q])
    gate = {"amp": float(p["gain"][q]), "phase": math.radians(float(p["phase"][q]))}
    if p["type"][q] == "gauss":
        return {**gate, "env": "gaussian", "dur": inc * sigma, "kwargs": {"sigmas": inc / 2}}
    length = float(p["length"][q]) * US if "length" in p else sigma
    return {**gate, "env": "square", "dur": length, "kwargs": {}}


def from_slab(yml, q: int = 0) -> Config:
    """Load qubit `q` of a slab config. The π/2 gates (`x90`, `EF/x90`) are the π pulse at half
    gain, as slab plays them."""
    with open(yml) as f:
        tree = yaml.safe_load(f)
    qb, ro = tree["device"]["qubit"], tree["device"]["readout"]
    cfg = Config()
    cfg._slab = {"tree": tree, "q": q}
    cfg[f"qubit/{q}/freq"] = float(qb["f_ge"][q]) * MHZ
    cfg[f"qubit/{q}/EF/freq"] = float(qb["f_ef"][q]) * MHZ
    cfg[f"qubit/{q}/kappa"] = float(qb["kappa"][q]) * MHZ
    cfg[f"qubit/{q}/T1"] = float(qb["T1"][q]) * US
    cfg[f"qubit/{q}/T2"] = float(qb["T2r"][q]) * US
    cfg[f"qubit/{q}/T2e"] = float(qb["T2e"][q]) * US
    cfg[f"qubit/{q}/tuned_up"] = bool(qb["tuned_up"][q])
    for ours, theirs in GATES:
        gate = _gate(qb["pulses"][theirs], q)
        cfg[f"qubit/{q}/{ours}"] = gate
        cfg[f"qubit/{q}/{ours}90"] = {**gate, "amp": gate["amp"] / 2}
    cfg[f"readout/{q}/freq"] = float(ro["frequency"][q]) * MHZ
    cfg[f"readout/{q}/amp"] = float(ro["gain"][q])
    cfg[f"readout/{q}/dur"] = float(ro["readout_length"][q]) * US
    cfg[f"readout/{q}/demod/dur"] = float(ro["readout_length"][q]) * US
    cfg[f"readout/{q}/demod/delay"] = float(ro["trig_offset"][q]) * US
    cfg[f"readout/{q}/demod/phase"] = math.radians(float(ro["phase"][q]))
    cfg[f"readout/{q}/fidelity"] = (float(ro["fidelity"][q]) + 1) / 2
    cfg[f"readout/{q}/kappa"] = float(ro["kappa"][q]) * MHZ
    cfg[f"readout/{q}/lamb"] = float(ro["lamb"][q]) * MHZ
    cfg[f"readout/{q}/qi"] = float(ro["qi"][q]) * Q_UNIT
    cfg[f"readout/{q}/qe"] = float(ro["qe"][q]) * Q_UNIT
    cfg["reset/relax"] = float(ro["final_delay"][q]) * US
    return cfg


def save_slab(cfg: Config, yml) -> None:
    """Write the calibrated fields of the loaded qubit back into a copy of the loaded tree.
    `temp` is millikelvin and `pop` the excited-to-ground population ratio, as slab's
    `measure_temp` stores them."""
    src = getattr(cfg, "_slab", None)
    if src is None:
        raise RuntimeError("save_slab needs a Config loaded by from_slab")
    q = src["q"]
    tree = copy.deepcopy(src["tree"])
    qb, ro = tree["device"]["qubit"], tree["device"]["readout"]

    def put(section, key, value):
        section[key][q] = round(float(value), 4)

    put(qb, "f_ge", cfg[f"qubit/{q}/freq"] / MHZ)
    put(qb, "f_ef", cfg[f"qubit/{q}/EF/freq"] / MHZ)
    put(qb, "kappa", cfg[f"qubit/{q}/kappa"] / MHZ)
    put(qb, "T1", cfg[f"qubit/{q}/T1"] / US)
    put(qb, "T2r", cfg[f"qubit/{q}/T2"] / US)
    put(qb, "T2e", cfg[f"qubit/{q}/T2e"] / US)
    qb["tuned_up"][q] = bool(cfg[f"qubit/{q}/tuned_up"])
    if f"qubit/{q}/temp" in cfg:
        put(qb, "temp", cfg[f"qubit/{q}/temp"] * 1e3)
        put(qb, "pop", cfg[f"qubit/{q}/pop"])
    for ours, theirs in GATES:
        put(qb["pulses"][theirs], "gain", cfg[f"qubit/{q}/{ours}/amp"])
    put(ro, "frequency", cfg[f"readout/{q}/freq"] / MHZ)
    put(ro, "gain", cfg[f"readout/{q}/amp"])
    put(ro, "readout_length", cfg[f"readout/{q}/demod/dur"] / US)
    put(ro, "phase", math.degrees(cfg[f"readout/{q}/demod/phase"]))
    put(ro, "fidelity", 2 * cfg[f"readout/{q}/fidelity"] - 1)
    put(ro, "kappa", cfg[f"readout/{q}/kappa"] / MHZ)
    put(ro, "lamb", cfg[f"readout/{q}/lamb"] / MHZ)
    put(ro, "qi", cfg[f"readout/{q}/qi"] / Q_UNIT)
    put(ro, "qe", cfg[f"readout/{q}/qe"] / Q_UNIT)
    with open(yml, "w") as f:
        yaml.safe_dump(tree, f, default_flow_style=None, sort_keys=False)
