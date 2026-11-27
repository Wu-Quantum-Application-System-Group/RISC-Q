"""The hardware notebook `lab/tune_qubits_victor.ipynb` cannot run in CI — it needs the ZCU216
behind the board server. This is its dry run: every code cell executed as written, against the
real `victor-1q` map and the slab config of record, with only the board replaced (the responder
answers every run with zeros, the raw trace with a delayed tone). The calibrations compile for
real, so a sweep that does not fit the build — a probe longer than the envelope RAM, a span
through the DAC fold, too many slots, a trace longer than `rob_depth` — fails here instead of in
front of the fridge. Nothing is asserted about physics: there is none in the answers."""

import json
import math
import types
from pathlib import Path

import numpy as np
import pytest

from riscq import run as rq
from riscq.map import ADC_BATCH

ROOT = Path(__file__).resolve().parents[2]
# (notebook, build config, the readout tone as the 2 GS/s ADC sees it, setups at least)
BUILDS = [("tune_qubits_victor.ipynb", "victor-1q", 614.8215e6, 25)]


@pytest.mark.parametrize("notebook, name, tone, setups", BUILDS)
def test_the_hardware_notebook_dry_runs_on_the_victor_build(responder, monkeypatch, notebook, name, tone, setups):
    NOTEBOOK = ROOT / "lab" / notebook
    VICTOR = ROOT / "software" / "configs" / f"{name}.json"
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    r = responder(VICTOR)
    r.answer(lambda progs, params: {q: {"out": np.zeros(p.arrays["out"], dtype=np.int64)}
                                    for q, p in progs.items()})
    drv = r.drv
    drv.board = types.SimpleNamespace(info=lambda: {"bundle": name}, bundles=lambda: {},
                                      rfb_info=lambda: {}, rfb_set_dac=lambda *a, **k: None,
                                      rfb_set_adc=lambda *a, **k: None, get_params=drv.sim.get_params)
    drv.close = lambda: None
    monkeypatch.setattr("riscq.driver.remote.RemoteDriver", lambda *a, **k: drv)
    monkeypatch.setattr(plt, "show", lambda *a, **k: plt.close("all"))

    def read_robs(drv_, m, nbytes=None):
        """A readout tone that reaches the ADC 0.58 us (290 batches) after the drive starts."""
        n = np.arange(nbytes // 4)
        w = 2 * math.pi * tone / (ADC_BATCH * m.params.dsp_freq_hz)
        return np.rint(2000 * np.cos(w * n) * (n >= 290 * ADC_BATCH)).astype(np.int32)

    monkeypatch.setattr(rq, "read_robs", read_robs)

    ns: dict = {}
    cells = [c for c in json.loads(NOTEBOOK.read_text())["cells"] if c["cell_type"] == "code"]
    for i, cell in enumerate(cells):
        src = "\n".join(line for line in "".join(cell["source"]).splitlines()
                        if not line.startswith("%"))
        exec(compile(src, f"{NOTEBOOK.name}[code cell {i}]", "exec"), ns)

    assert ns["m"].params.name == name and len(r.setups) > setups
    # the one cell with a real answer: the trace's edge is the planted flight time
    assert ns["cfg"]["readout/0/demod/delay"] == pytest.approx(290 / ns["m"].params.dsp_freq_hz, abs=2.1 / ns["m"].params.dsp_freq_hz)   # the edge is good to two batches
