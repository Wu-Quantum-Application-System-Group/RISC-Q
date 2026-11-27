# lab — notebooks and configs tied to one lab's hardware

The slab single-qubit tune-up and the setups it runs on: the victor fridge (`victor-1q` build) and
the ST bench (`victor-1q-st`), each with its station config of record. They are kept out of
`examples/` because they describe one lab's qubits rather than show how to use riscq, and they live
on this `victor-qubit` branch only, not on `main`. The calibration code they drive
(`riscq.cal.adapters.slab`, `riscq.cal.process.slab`) and the build configs
(`software/configs/victor-*.json`, `sim-victor.json`) are on `main` too.

| Notebook | What it shows |
|---|---|
| [`tune_qubits_victor_cosim.ipynb`](tune_qubits_victor_cosim.ipynb) | the **slab single-qubit tune-up** — the QICK notebook `tune_qubits_basic_coherence_1.ipynb` section for section on the one-core `sim-victor` build: time of flight → qubit spectroscopy (+ power sweep) → Rabi (+ amplitude and length chevrons) → Ramsey → T1 → echo, all on **averaged IQ** (`readout='iqsum'`, no discriminator, one exact shot a point), then single shot → readout optimisation → the EF chain. The config of record is a slab YAML ([`tune_qubits_victor_cosim.yml`](tune_qubits_victor_cosim.yml)) through `from_slab` / `save_slab`; it ends by asserting the planted frequencies, π amplitudes and coherence times came back. ~6 min |
| [`tune_qubits_victor.ipynb`](tune_qubits_victor.ipynb) | **the slab tune-up on the real chip** — the hardware twin of `tune_qubits_victor_cosim.ipynb`: the reference session's own sweep sizes on the `victor-1q` bundle (gate DAC 0, readout DAC 3, demod ADC 5) over `RemoteDriver`, through the slab config of record ([`qec_test_coherence.yml`](qec_test_coherence.yml)). Carries the cells the co-sim cannot check — the resonator hanger fit, the punch-out Lamb shift, the qubit temperature — and ends with a table against the reference session's numbers. The RF board is configured through QICK on the board beforehand. Dry-run cell by cell in `software/tests/test_notebook_victor.py`; awaits a board session |
| [`tune_qubits_st.ipynb`](tune_qubits_st.ipynb) | the same tune-up code as `tune_qubits_victor.ipynb` on the `victor-1q-st` bundle (gate DAC 0, readout DAC 3, demod ADC 8 = RF-In 4), reproducing the reference notebook `tune_qubits_umd (1).ipynb` through its slab config ([`qubit_umd.yml`](qubit_umd.yml)): time of flight → resonator (+ hanger fit, punch-out) → qubit spectroscopy → amplitude Rabi → Ramsey → T1 → echo → single shot, then a table against the reference's numbers. Executed on the board (outputs kept); the traces are saved to [`tune_qubits_st_data.npz`](tune_qubits_st_data.npz) |
| [`tune_qubits_st_qick.ipynb`](tune_qubits_st_qick.ipynb) | the QICK side of the same comparison — the same steps and settings as plain QICK `AveragerProgramV2` programs, run on the board itself with the `qick` package and the `qick_216_rfbv2.bit` firmware (no riscq) |
| [`tune_qubits_umd_reference.ipynb`](tune_qubits_umd_reference.ipynb) | the reference itself: the colleague's `slab_qick_calib` (QICK) tune-up session on the ST bench, with its recorded outputs, that `tune_qubits_st.ipynb` reproduces. It reads [`qubit_umd.yml`](qubit_umd.yml) from its own `configs/` folder. Kept as received, except that the Windows user name in its paths reads `<user>` |

| File | What |
|---|---|
| [`qec_test_coherence.yml`](qec_test_coherence.yml) | the victor station's slab config of record (`tune_qubits_victor.ipynb`; asserted by `software/tests/test_slab.py`) |
| [`qubit_umd.yml`](qubit_umd.yml) | the ST bench's slab config of record (`tune_qubits_st.ipynb`, `tune_qubits_st_qick.ipynb`, `tune_qubits_umd_reference.ipynb`) |
| [`tune_qubits_victor_cosim.yml`](tune_qubits_victor_cosim.yml) | the co-sim twin's planted-truth config |
| [`tune_qubits_st_data.npz`](tune_qubits_st_data.npz) | the ST board session's results, saved by `tune_qubits_st.ipynb`'s last cell |

Tests that depend on this folder are in `software/tests/` (they need its fixtures) and, like it, are
on this branch only: `test_notebook_victor.py` dry-runs `tune_qubits_victor.ipynb` cell by
cell on the `victor-1q` map, and `test_slab.py` checks the slab adapter against
`qec_test_coherence.yml`. The notebooks find their files through the installed `riscq` package, so
they run from any working directory, like the ones in `examples/`.
