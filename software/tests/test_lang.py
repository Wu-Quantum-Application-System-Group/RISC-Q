"""M2b host acceptance: the @kernel front end + C backend without a simulator — the fail-loud
catalogue, dead-branch ParamTable elimination, the D-RAM overflow link error,
#line-mapped gcc diagnostics, and the reference rabi kernel on the ParamTable model."""

import inspect
import re
from pathlib import Path

import pytest

import riscq.build as build
from riscq.lang import (Array, Channel, KernelCompileError, ParamTable, Slot, compile_kernel,
                        comptime, export, kernel)
from riscq.map import LEAD, READOUT_LEAD, SocMap, SocParams
from riscq.pulses import Pulse, envelopes, units

CONFIGS = Path(__file__).resolve().parents[1] / "configs"
RELAX = 2500                # closure constant used by the rabi kernel
BAD_CONST = "not an int"    # closure name that must NOT fold


@pytest.fixture()
def m() -> SocMap:
    return SocMap(SocParams.load(CONFIGS / "sim-2q.json"))


@pytest.fixture(autouse=True)
def _tmp_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(build, "BUILD_ROOT", tmp_path)


def _gate_table():
    return ParamTable(0, 50e6,
                      {"x90": Pulse(envelopes.gaussian(64, 3.0), amp=0.5, phase=0.3),
                       "x180": Pulse(envelopes.gaussian(64, 2.0), amp=1.0)})


def _ro_table():
    return ParamTable(1, -40e6, {"probe": Pulse(envelopes.square(24), amp=0.3)})


# ── 8. fail-loud catalogue: KernelCompileError with file:line + source ──

@kernel
def k_unsupported(out: export[Array]):
    out[0] = (1, 2)


@kernel
def k_float(out: export[Array]):
    out[0] = 1.5


@kernel
def k_unknown(out: export[Array]):
    out[0] = undefined_name_xyz  # noqa: F821


@kernel
def k_nonint_fold(out: export[Array]):
    out[0] = BAD_CONST


@kernel
def k_too_many(ro: comptime[ParamTable]):
    init_pulse_params(ro.pulses)  # noqa: F821


@kernel
def k_bad_key(gate: comptime[ParamTable]):
    play(gate.ch, gate["nope"], 0)  # noqa: F821


@kernel
def k_runtime_key(gate: comptime[ParamTable], i: export[int]):
    play(gate.ch, gate[i], 0)  # noqa: F821


@kernel
def k_pulses_value(gate: comptime[ParamTable], out: export[Array]):
    out[0] = gate.pulses  # noqa: F821


@kernel
def k_table_as_channel(gate: comptime[ParamTable]):
    play(gate, gate["x90"], 0)  # noqa: F821


@kernel
def k_store_into_table(gate: comptime[ParamTable]):
    gate["x90"] = 1


@kernel
def k_ptr_of_int(out: export[Array], n: export[int]):
    p = ptr(n)  # noqa: F821
    p[0] = 1


@kernel
def k_ptr_where_int(out: export[Array]):
    p = ptr(out)  # noqa: F821
    out[0] = p * 2


@kernel
def k_subscript_int(out: export[Array], n: export[int]):
    out[0] = n[0]


@kernel
def k_const_oob(out: export[Array]):
    out[9] = 1


@kernel
def k_reserved(__rq_bad: export[int]):
    pass


OUT4 = dict(out=Array(4))
_TWO_RO = dict(tables=dict(ro=ParamTable(1, 40e6,
              {"a": Pulse(envelopes.square(8), amp=0.5),
               "b": Pulse(envelopes.square(8), amp=0.5)})))
_GATE = dict(tables=dict(gate=ParamTable(0, 50e6, {"x90": Pulse(envelopes.square(8), amp=0.5)})))
FAIL_CASES = [
    ("unsupported-node", k_unsupported, OUT4, r"unsupported expression"),
    ("float-literal", k_float, OUT4, r"float literal"),
    ("unknown-name", k_unknown, OUT4, r"unknown name"),
    ("non-int-fold", k_nonint_fold, OUT4, r"does not fold to an int"),
    ("too-many-pulses", k_too_many, _TWO_RO, r"only 1 slot"),
    ("undeclared-gate-key", k_bad_key, _GATE, r"no gate 'nope'"),
    ("runtime-gate-key", k_runtime_key, _GATE, r"runtime value 'i' read in a comptime context"),
    ("pulses-as-bare-value", k_pulses_value, dict(out=Array(1), **_GATE),
     r"only valid as a call argument"),
    ("table-as-a-channel", k_table_as_channel, _GATE, r"on the core it is its channel \(\.ch\)"),
    ("store-into-compile-time-data", k_store_into_table, _GATE, r"cannot assign into 'gate'"),
    ("ptr-of-non-array", k_ptr_of_int, OUT4, r"ptr\(\) of a non-Array"),
    ("ptr-where-int", k_ptr_where_int, OUT4, r"a ptr where an int is expected"),
    ("subscript-plain-int", k_subscript_int, OUT4, r"subscripting a plain int"),
    ("const-index-oob", k_const_oob, OUT4, r"constant index 9 outside"),
    ("reserved-rq-param", k_reserved, {}, r"reserved '__rq_' prefix"),
]


@pytest.mark.parametrize("case", FAIL_CASES, ids=[c[0] for c in FAIL_CASES])
def test_fail_loud(case, m):
    _, k, kwargs, pattern = case
    with pytest.raises(KernelCompileError, match=pattern) as ei:
        compile_kernel(k, m, **kwargs)
    msg = str(ei.value)
    assert re.search(r"test_lang\.py:\d+", msg), f"no file:line in: {msg}"


# ── host-side ValueErrors when a ParamTable is built or bound ──

def test_pulse_freq_must_match_table_carrier(m):
    with pytest.raises(ValueError, match="!= table carrier"):
        ParamTable(0, 50e6, {"x": Pulse(envelopes.square(8), amp=0.5, freq_hz=30e6)})


def test_unknown_channel_index(m):
    @kernel
    def k(bad: comptime[ParamTable]):
        init_pulse_params(bad.pulses)  # noqa: F821

    table = ParamTable(5, 50e6, {"x": Pulse(envelopes.square(8), amp=0.5)})
    with pytest.raises(ValueError, match="unknown channel index"):
        compile_kernel(k, m, tables=dict(bad=table))


def test_two_tables_one_channel(m):
    @kernel
    def k(a: comptime[ParamTable], b: comptime[ParamTable]):
        init_pulse_params(a.pulses)  # noqa: F821
        init_pulse_params(b.pulses)  # noqa: F821

    t0 = ParamTable(0, 50e6, {"x": Pulse(envelopes.square(8), amp=0.5)})
    t1 = ParamTable(0, 60e6, {"y": Pulse(envelopes.square(8), amp=0.5)})
    with pytest.raises(ValueError, match="both bind channel 0"):
        compile_kernel(k, m, tables=dict(a=t0, b=t1))


# ── 2. an Array exceeding D-RAM is a loud link error at compile_kernel time ──

def test_array_exceeding_dram_is_link_error(m):
    @kernel
    def big(buf: export[Array]):
        buf[0] = 1

    with pytest.raises(RuntimeError, match="overflows RAM"):
        compile_kernel(big, m, buf=Array(8192))   # 32 KB > 16 KB RAM


# ── 5. a ParamTable used only in a dead branch needs no binding on that specialization ──

def test_dead_branch_table(m):
    @kernel
    def k(core: comptime[int], gate: comptime[ParamTable], extra: comptime[ParamTable],
          gap: export[int]):
        init_pulse_params(gate.pulses)  # noqa: F821
        set_freq(gate.ch, gate.freq)  # noqa: F821
        t = now() + LEAD  # noqa: F821
        play(gate.ch, gate["x90"], t)  # noqa: F821
        if comptime(core == 1):
            play(extra.ch, extra["y"], t + gap)  # noqa: F821
        wait_until(t + gap)  # noqa: F821

    gate_t = ParamTable(0, 50e6, {"x90": Pulse(envelopes.gaussian(64, 3.0), amp=0.5)})
    p0 = compile_kernel(k, m, tables=dict(gate=gate_t), core=0)
    assert set(p0.tables) == {"gate"}
    assert "extra" not in p0.tables and "extra" not in p0.c_source, "dead table leaked"
    with pytest.raises(KernelCompileError, match="'extra'"):
        compile_kernel(k, m, tables=dict(gate=gate_t), core=1)


# ── 6. undefined function: the gcc error points at the kernel's PYTHON file:line ──

def test_undefined_function_error_points_at_kernel_line(m):
    @kernel
    def k(out: export[Array]):
        out[0] = definitely_not_an_op(3)  # noqa: F821

    src, first = inspect.getsourcelines(k.fn)
    line = first + next(i for i, s in enumerate(src) if "definitely_not_an_op" in s)
    with pytest.raises(RuntimeError) as ei:
        compile_kernel(k, m, out=Array(1))
    msg = str(ei.value)
    assert "test_lang.py" in msg and f":{line}:" in msg, f"gcc error not at python line: {msg}"
    assert "definitely_not_an_op" in msg


# ── 9. the reference rabi kernel compiles; the generated C folds every table surface ──

def test_spec_rabi_kernel_compiles(m):
    @kernel
    def rabi(gate: comptime[ParamTable], ro: comptime[ParamTable], counts: export[Array],
             n_amps: export[int], amp0: export[int], damp: export[int],
             shots: export[int], t_gate: export[int], t_ro: export[int],
             dur_ro: export[int]):
        init_pulse_params(gate.pulses)  # noqa: F821
        init_pulse_params(ro.pulses)  # noqa: F821
        set_freq(gate.ch, gate.freq)  # noqa: F821
        set_freq(ro.ch, ro.freq)  # noqa: F821
        amp = amp0
        for i in range(n_amps):
            set_amp(gate.ch, gate["x90"], amp)  # noqa: F821
            n1 = 0
            for s in range(shots):
                t = now() + LEAD  # noqa: F821
                play(gate.ch, gate["x90"], t)  # noqa: F821
                play(ro.ch, ro["probe"], t + t_gate + t_ro)  # noqa: F821  firing the readout IS the readout
                wait_until(t + t_gate + t_ro + READOUT_LEAD)  # noqa: F821  past the window's opening
                n1 = n1 + read_res()  # noqa: F821
                wait_until(t + t_gate + t_ro + dur_ro + RELAX)  # noqa: F821
            counts[i] = n1
            amp = amp + damp

    gate_t, ro_t = _gate_table(), _ro_table()
    prog = compile_kernel(rabi, m, tables=dict(gate=gate_t, ro=ro_t), counts=Array(31))
    c = prog.c_source

    # params ABI: user params as RQ_PARAM .data globals, the sized (.bss) result array
    for p in ("n_amps", "amp0", "damp", "shots", "t_gate", "t_ro", "dur_ro"):
        assert f"volatile int32_t RQ_PARAM {p} = 0;" in c
        assert prog.params[p] is None
    assert "volatile int32_t counts[31];" in c
    assert prog.arrays == {"counts": 31}

    # each live table -> a .data struct rq_slot[]; NO compiler prologue (main opens with the body)
    assert "volatile struct rq_slot gate[2] RQ_PARAM = {0};" in c
    assert "volatile struct rq_slot ro[1] RQ_PARAM = {0};" in c
    assert "set_start(" not in c, "no implicit prologue — the kernel programs the table itself"

    # the four table surfaces fold: .pulses -> triple, table -> RF_CHi base, .freq -> code,
    # ["x90"] -> slot 0
    assert "init_pulse_params(RF_CH0, gate, 2);" in c
    assert "init_pulse_params(RF_CH1, ro, 1);" in c
    # .freq folds to the carrier as the SEATED register word (ParamTable.freq_code = freq_to_code)
    # — emitted raw, a one-`lui` load
    assert f"set_freq(RF_CH0, {gate_t.freq_code(m)});" in c
    assert f"set_freq(RF_CH1, {ro_t.freq_code(m)});" in c
    assert "set_amp(RF_CH0, 0, amp);" in c   # a param name emits verbatim; the host seats its value
    assert "play(RF_CH0, 0, t);" in c and "play(RF_CH1, 0," in c

    # both loops; #line mapping back to this file
    assert c.count("for (") == 2
    assert "#line" in c and "test_lang.py" in c

    # per-slot design-time codes for riscq.run + the per-channel envelope images
    assert set(prog.tables) == {"gate", "ro"}
    # slot codes are stored PLAIN (load_tables seats them for the register)
    assert prog.tables["gate"] == [
        (units._phase_code(0.3), units._amp_code(0.5), 0, 16),   # x90: gaussian(64) -> 16 lines
        (0, units._amp_code(1.0), 16, 16),                       # x180: distinct env at line 16
    ]
    assert prog.tables["ro"] == [(0, units._amp_code(0.3), 0, 24)]  # probe: square(24), 1 spl
    assert set(prog.envelopes) == {0, 1}   # gate + ro channel indices


# ── 10. channels by name, per core ──

def test_param_table_from_channel_info_compiles_the_same(m):
    @kernel
    def k(gate: comptime[ParamTable]):
        init_pulse_params(gate.pulses)  # noqa: F821
        play(gate.ch, gate["x90"], now() + LEAD)  # noqa: F821

    pulses = {"x90": Pulse(envelopes.square(16), amp=0.5)}
    by_index = compile_kernel(k, m, tables=dict(gate=ParamTable(0, 50e6, pulses)))
    by_name = compile_kernel(k, m, tables=dict(gate=ParamTable(m.channel_named("gate"), 50e6,
                                                               pulses)))
    assert by_name.c_source == by_index.c_source and "RF_CH0" in by_name.c_source
    assert by_name.image.data == by_index.image.data
    assert (by_name.core, by_index.core) == (0, 0)


def _hetero_map() -> SocMap:
    """A build whose two cores have DIFFERENT channel lists (tests/test_spec.py::_hetero)."""
    from riscq.spec import ChannelSpec, CoreSpec, SocSpec
    q = CoreSpec("q0", (ChannelSpec("gate", "pulse", 8, 1024, 4, dac=0),
                        ChannelSpec("ro", "pulse", 1, 1024, 16, dac=8, trace=True),
                        ChannelSpec("demod", "demod", 1, 1024, 4, adc=12)))
    p = CoreSpec("loader", (ChannelSpec("aom", "pulse", 8, 1024, 4, dac=3),), role="process")
    return SocMap(SocSpec("hetero", (q, p), 5e8))


def test_compile_for_another_core_uses_that_cores_channels():
    hm = _hetero_map()

    @kernel
    def k(aom: comptime[ParamTable]):
        init_pulse_params(aom.pulses)  # noqa: F821
        play(aom.ch, aom["sq"], now() + LEAD)  # noqa: F821

    table = ParamTable(hm.channel_named("aom", 1), 20e6,
                       {"sq": Pulse(envelopes.square(16), amp=0.5)})
    prog = compile_kernel(k, hm, tables=dict(aom=table), core=1)
    assert prog.core == 1
    header = hm.gen_header(1)
    assert "#define RQ_CH_AOM 0x10000" in header and "RQ_GATE" not in header

    # core 0's gate ChannelInfo is not this core's channel — fail loud, never silently retarget
    wrong = ParamTable(hm.channel_named("gate", 0), 20e6,
                       {"sq": Pulse(envelopes.square(16), amp=0.5)})
    with pytest.raises(ValueError, match="resolved on core 0"):
        compile_kernel(k, hm, tables=dict(aom=wrong), core=1)


# ── 11. comptime: ONE word marks everything the compiler does ──

def _body(prog) -> str:
    """main()'s statements, without the #line directives."""
    c = prog.c_source[prog.c_source.index("int main(void)"):]
    return "\n".join(ln for ln in c.splitlines() if not ln.startswith("#line"))


def test_comptime_block_runs_on_the_host_and_the_loop_is_unrolled(m):
    @kernel
    def k(gate: comptime[ParamTable], phases: comptime[list], shots: export[int]):
        with comptime:                                   # plain python: floats, a comprehension
            codes = [units.phase_to_code(p) for p in phases]
            gap = round(1.5 * 16)
        init_pulse_params(gate.pulses)  # noqa: F821
        for s in range(shots):                           # a loop on the core
            t = now() + LEAD  # noqa: F821
            for i, c in comptime(enumerate(codes)):      # unrolled: one copy per code
                set_phase(gate.ch, gate["x90"], c)  # noqa: F821
                play(gate.ch, gate["x90"], t + i * gap)  # noqa: F821

    phases = [0.0, 0.5, 1.0]
    prog = compile_kernel(k, m, tables=dict(gate=_gate_table()), phases=phases)
    c = _body(prog)
    assert c.count("for (") == 1 and "for (s = 0; s < shots; s += 1)" in c
    for i, p in enumerate(phases):
        assert f"set_phase(RF_CH0, 0, {units.phase_to_code(p)});" in c
        assert f"play(RF_CH0, 0, t + {i * 24});" in c
    assert c.count("play(") == 3
    assert prog.params == {"shots": None}, "a comptime parameter is not a word of RAM"
    assert "codes" not in prog.c_source and "gap" not in prog.c_source


def test_comptime_if_is_decided_by_the_compiler_and_the_marker_is_mandatory(m):
    @kernel
    def k(core: comptime[int], gate: comptime[ParamTable], extra: comptime[ParamTable]):
        init_pulse_params(gate.pulses)  # noqa: F821
        if comptime(core == 1):
            init_pulse_params(extra.pulses)  # noqa: F821
        elif comptime(core == 2):
            wait_until(7)  # noqa: F821
        else:
            wait_until(9)  # noqa: F821

    tables = dict(gate=_gate_table())
    c = _body(compile_kernel(k, m, tables=tables, core=0))
    assert "if (" not in c and "wait_until(9);" in c and "wait_until(7)" not in c
    # the dead arm is never looked at: `extra` needs a binding only where it is used
    with pytest.raises(KernelCompileError, match="comptime parameter 'extra' has no binding"):
        compile_kernel(k, m, tables=tables, core=1)

    @kernel
    def k_unmarked(core: comptime[int], out: export[Array]):
        if core == 0:
            out[0] = 1

    with pytest.raises(KernelCompileError, match=r"known at compile time — write `if comptime"):
        compile_kernel(k_unmarked, m, out=Array(1))

    @kernel
    def k_runtime_cond(out: export[Array], n: export[int]):
        if comptime(n > 3):
            out[0] = 1

    for bindings in ({}, dict(n=5)):     # a runtime `int` stays runtime even when it is pinned
        with pytest.raises(KernelCompileError, match="runtime value 'n' read in a comptime"):
            compile_kernel(k_runtime_cond, m, out=Array(1), **bindings)


def test_a_pinned_int_is_a_literal_but_stays_a_runtime_value(m):
    @kernel
    def k(out: export[Array], n: export[int], flag: export[int]):
        if flag == 1:
            out[0] = n
        else:
            out[0] = 0 - n

    free = compile_kernel(k, m, out=Array(1))
    assert "if (flag == 1)" in free.c_source and set(free.params) == {"n", "flag"}
    pinned = compile_kernel(k, m, out=Array(1), n=7, flag=1)
    c = _body(pinned)
    # same statements whatever the caller binds: both arms are compiled, gcc drops the dead one
    assert "if (1 == 1)" in c and "out[0] = 7;" in c and "out[0] = 0 - 7;" in c
    assert pinned.params == {} and "RQ_PARAM" not in pinned.c_source
    assert pinned.bindings == {"n": 7, "flag": 1}


def test_a_comptime_parameter_is_bound_where_it_is_used(m):
    @kernel
    def k(core: comptime[int], out: export[Array], n: comptime[int]):
        if comptime(core == 1):
            out[0] = n
        out[1] = 5

    assert "out[1] = 5;" in compile_kernel(k, m, core=0, out=Array(2)).c_source
    with pytest.raises(KernelCompileError, match="comptime parameter 'n' has no binding"):
        compile_kernel(k, m, core=1, out=Array(2))
    assert "out[0] = 3;" in compile_kernel(k, m, core=1, out=Array(2), n=3).c_source


def test_a_table_is_the_python_object_inside_comptime(m):
    @kernel
    def k(gate: comptime[ParamTable]):
        init_pulse_params(gate.pulses)        # noqa: F821  core view: (channel, table, count)
        t = now() + LEAD  # noqa: F821
        for name in comptime(gate.pulses):    # host view: the real dict
            play(gate.ch, gate[name], t)  # noqa: F821
        with comptime:
            last = list(gate.pulses)[-1]
        set_amp(gate.ch, gate[last], gate[last].amp)  # noqa: F821

    c = _body(compile_kernel(k, m, tables=dict(gate=_gate_table())))
    assert "init_pulse_params(RF_CH0, gate, 2);" in c
    assert "play(RF_CH0, 0, t);" in c and "play(RF_CH0, 1, t);" in c
    assert f"set_amp(RF_CH0, 1, {units._amp_code(1.0)});" in c


def test_the_marker_selects_the_arithmetic(m):
    @kernel
    def k(out: export[Array]):
        out[0] = comptime(-7 // 2)        # the host's arithmetic: python floors
        out[1] = -7 // 2                  # the core's arithmetic (folded): C truncates
        out[2] = comptime(2 ** 40 >> 20)  # unbounded on the host; only the result must fit

    c = _body(compile_kernel(k, m, out=Array(3)))
    assert "out[0] = -4;" in c and "out[1] = -3;" in c and f"out[2] = {1 << 20};" in c


def test_a_kernel_with_comptime_still_runs_as_plain_python(m):
    """`comptime` is inert in plain python, so a kernel is still its own golden model: the python
    run and the compiled statements agree (the RTL lock-step is tests/test_kernel.py)."""
    @kernel
    def k(out: export[Array], n: comptime[int], scale: comptime[float], x: export[int]):
        with comptime:
            w = [round(scale * i) for i in range(n)]
        acc = 0
        for i, wi in comptime(enumerate(w)):
            acc = acc + wi * x
            out[i] = acc
        if comptime(n > 2):
            out[n] = 1
        else:
            out[n] = 2

    out = [0] * 6
    k.fn(out=out, n=3, scale=1.5, x=4)
    assert out == [0, 8, 20, 1, 0, 0]
    c = _body(compile_kernel(k, m, out=Array(6), n=3, scale=1.5))
    assert "acc = acc + 2 * x;" in c and "out[2] = acc;" in c and "out[3] = 1;" in c
    assert "out[3] = 2;" not in c and "for (" not in c and "if (" not in c


@kernel
def k_ct_bare_table(gate: ParamTable):
    pass


@kernel
def k_ct_array(out: comptime[Array]):
    pass


@kernel
def k_ct_core_int(core: export[int]):
    pass


@kernel
def k_ct_float_crosses(out: export[Array]):
    with comptime:
        x = 1.5
    out[0] = x


@kernel
def k_ct_too_big(out: export[Array]):
    with comptime:
        big = 1 << 40
    out[0] = big


@kernel
def k_ct_reads_runtime(out: export[Array]):
    t = out[0]
    with comptime:
        y = t + 1
    out[1] = y


@kernel
def k_ct_runtime_assign(out: export[Array]):
    with comptime:
        n = 3
    n = n + 1
    out[0] = n


@kernel
def k_ct_comptime_assign(out: export[Array]):
    t = out[0]
    with comptime:
        t = 2
    out[1] = t


@kernel
def k_ct_break(out: export[Array], n: export[int]):
    for i in range(n):
        for j in comptime(range(2)):
            if out[j] == i:
                break


@kernel
def k_ct_raises(out: export[Array]):
    with comptime:
        a = 1
        b = a // 0
    out[0] = b


@kernel
def k_ct_other_with(out: export[Array]):
    with open("x"):
        out[0] = 1


@kernel
def k_ct_bare_call(out: export[Array]):
    comptime(3)
    out[0] = 1


@kernel
def k_ct_list_value(out: export[Array]):
    with comptime:
        codes = [1, 2]
    out[0] = codes


COMPTIME_FAIL_CASES = [
    ("bare-ParamTable", k_ct_bare_table, {}, r"annotate 'gate' comptime\[ParamTable\]"),
    ("comptime-Array", k_ct_array, {}, r"annotate 'out' export\[Array\]"),
    ("core-int", k_ct_core_int, {}, r"'core' is the compile target"),
    ("float-crosses", k_ct_float_crosses, OUT4, r"comptime 'x' is a float — only an int crosses"),
    ("int32-range", k_ct_too_big, OUT4, r"outside int32 range"),
    ("runtime-read", k_ct_reads_runtime, OUT4, r"runtime value 't' read in a comptime context"),
    ("comptime-name-assigned-on-core", k_ct_runtime_assign, OUT4, r"'n' is a comptime name"),
    ("runtime-name-assigned-on-host", k_ct_comptime_assign, OUT4,
     r"'t' is a runtime local — a name is compile-time or runtime, never both"),
    ("break-in-unrolled", k_ct_break, OUT4, r"break/continue inside a `for \.\.\. in comptime"),
    ("host-exception", k_ct_raises, OUT4, r"comptime code raised ZeroDivisionError"),
    ("other-with", k_ct_other_with, OUT4, r"the only `with` in a kernel is `with comptime:`"),
    ("bare-comptime-call", k_ct_bare_call, OUT4, r"does nothing"),
    ("list-crosses", k_ct_list_value, OUT4, r"comptime 'codes' is a list — only an int crosses"),
]


@pytest.mark.parametrize("case", COMPTIME_FAIL_CASES, ids=[c[0] for c in COMPTIME_FAIL_CASES])
def test_comptime_fail_loud(case, m):
    _, k, kwargs, pattern = case
    with pytest.raises(KernelCompileError, match=pattern) as ei:
        compile_kernel(k, m, **kwargs)
    assert re.search(r"test_lang\.py:\d+", str(ei.value)), f"no file:line in: {ei.value}"


def test_a_host_exception_is_reported_at_the_kernel_line_that_raised_it(m):
    src, first = inspect.getsourcelines(k_ct_raises.fn)
    line = first + next(i for i, s in enumerate(src) if "a // 0" in s)
    with pytest.raises(KernelCompileError, match=rf"test_lang\.py:{line}: .*\n\s+b = a // 0"):
        compile_kernel(k_ct_raises, m, out=Array(4))


# ── 12. export, and kernels calling kernels ──
# Every parameter says who supplies it: comptime[...] the compiler, export[...] the host (a named
# global — the entry kernel's only runtime parameters), a bare int / Array the calling kernel.

@kernel
def poly(c: comptime[tuple], x: int):
    """Horner — the coefficients are folded in, `x` is passed by value."""
    acc = 0
    for ci in comptime(c):
        acc = acc * x + ci
    return acc


@kernel
def fill(out: Array, base: comptime[int], n: int):
    for i in range(n):
        out[base + i] = poly((1, 2), i)


@kernel
def train(gate: comptime[ParamTable], names: comptime[tuple], t: int):
    for i, name in comptime(enumerate(names)):
        play(gate.ch, gate[name], t + 40 * i)  # noqa: F821


@kernel
def nest(tree: comptime[tuple], out: Array, depth: int):
    """Recursion over compile-time data: a nested tuple of indices."""
    for node in comptime(tree):
        if comptime(isinstance(node, tuple)):
            for j in range(2):
                nest(node, out, depth + j)
        else:
            out[node] += depth


def _functions(prog) -> list[str]:
    """The C signatures of the called kernels, in emission order."""
    return re.findall(r"^static inline __attribute__\(\(always_inline\)\) (.*) \{$",
                      prog.c_source, re.M)


def test_a_kernel_calls_a_kernel(m):
    @kernel
    def k(gate: comptime[ParamTable], out: export[Array], n: export[int]):
        init_pulse_params(gate.pulses)  # noqa: F821
        fill(out, 0, n)                               # an export word, read once, by value
        fill(out, 4, 2)
        train(gate, ("x90", "x180"), now() + LEAD)    # noqa: F821 — the table passes through
        out[6] = poly((3, 0, 1), n) + poly((1, 2), out[0])

    prog = compile_kernel(k, m, tables=dict(gate=_gate_table()), out=Array(8))
    # one always-inlined C function per distinct piece of code: comptime arguments are folded in,
    # an int is a by-value parameter, an Array a pointer; the two poly((1, 2), ·) calls share one
    assert _functions(prog) == [
        "int32_t poly__0(int32_t x)",
        "void fill__1(volatile int32_t *out, int32_t n)",
        "void fill__2(volatile int32_t *out, int32_t n)",
        "void train__3(int32_t t)",
        "int32_t poly__4(int32_t x)",
    ]
    c = prog.c_source
    assert "out[0 + i] = poly__0(i);" in c and "out[4 + i] = poly__0(i);" in c
    assert "play(RF_CH0, 0, t + 0);" in c and "play(RF_CH0, 1, t + 40);" in c
    assert f"train__3(now() + {LEAD});" in _body(prog)
    assert "out[6] = poly__4(n) + poly__0(out[0]);" in _body(prog)
    assert set(prog.params) == {"n"} and "gate" in prog.tables       # the program's globals


def test_recursion_over_compile_time_data_unfolds(m):
    @kernel
    def k(out: export[Array]):
        nest((0, (1, (0,))), out, 1)

    prog = compile_kernel(k, m, out=Array(2))
    assert len(_functions(prog)) == 3 and prog.c_source.count("for (j = 0; j < 2; j += 1)") == 2
    out = [0, 0]
    k(out)                                            # the same kernels as plain python
    assert out == [1 + (1 + 2) + (2 + 3), 1 + 2]


def test_a_passed_through_comptime_parameter_is_bound_where_it_is_used(m):
    @kernel
    def drive(gate: comptime[ParamTable], on: comptime[int], t: int):
        if comptime(on):
            play(gate.ch, gate["x90"], t)  # noqa: F821

    @kernel
    def k(drv: comptime[ParamTable], on: comptime[int], t: export[int]):
        drive(drv, on, t)

    assert "play(" not in compile_kernel(k, m, on=0).c_source           # no table needed
    bound = compile_kernel(k, m, on=1, tables=dict(drv=_gate_table()))
    assert "play(RF_CH0, 0, t);" in bound.c_source
    # the error names the ENTRY kernel's parameter, at the line that used it, and the call chain
    with pytest.raises(KernelCompileError) as ei:
        compile_kernel(k, m, on=1)
    assert re.search(r"tables=dict\(drv=<ParamTable>\)", str(ei.value))
    assert re.search(r'play\(gate\.ch, gate\["x90"\], t\)', str(ei.value))
    assert re.search(r"called from .*test_lang\.py:\d+", str(ei.value))


@kernel
def k_ex_bare_int(out: export[Array], n: int):
    out[0] = n


@kernel
def k_ex_bare_array(out: Array):
    out[0] = 1


@kernel
def k_ex_table(gate: export[ParamTable]):
    pass


@kernel
def k_ex_entry(out: export[Array]):
    out[0] = 1


@kernel
def k_ex_calls_entry(out: export[Array]):
    k_ex_entry(out)


@kernel
def k_ex_arity(out: export[Array]):
    fill(out, 0)


@kernel
def k_ex_void_value(out: export[Array]):
    out[0] = fill(out, 0, 2)


@kernel
def k_ex_early_return(x: int):
    if x > 0:
        return 1
    return 0


@kernel
def k_ex_calls_early(out: export[Array]):
    out[0] = k_ex_early_return(out[1])


@kernel
def k_ex_entry_return(out: export[Array]):
    return 0


@kernel
def k_ex_forever(n: int):
    k_ex_forever(n - 1)


@kernel
def k_ex_calls_forever(n: export[int]):
    k_ex_forever(n)


@kernel
def k_ex_array_arg(n: export[int]):
    fill(n, 0, 2)


@kernel
def k_ex_runtime_comptime(out: export[Array], n: export[int]):
    fill(out, n, 2)


@kernel
def k_ex_table_arg(out: export[Array]):
    train(_gate_table(), ("x90",), 0)


@kernel
def k_ex_assign_arg(x: int):
    x = x + 1
    return x


@kernel
def k_ex_calls_assign(out: export[Array]):
    out[0] = k_ex_assign_arg(1)


EXPORT_FAIL_CASES = [
    ("entry-bare-int", k_ex_bare_int, OUT4,
     r"'n' is a bare int — what a CALLING kernel passes — and the entry kernel has no caller"),
    ("entry-bare-Array", k_ex_bare_array, OUT4, r"annotate it export\[Array\]"),
    ("export-ParamTable", k_ex_table, {}, r"export\[\.\.\.\] takes int or Array"),
    ("call-an-entry-kernel", k_ex_calls_entry, OUT4,
     r"k_ex_entry\(\) has export parameters \('out'\) — it is an entry kernel"),
    ("arity", k_ex_arity, OUT4, r"fill\(\) takes 3 argument\(s\), got 2"),
    ("void-as-a-value", k_ex_void_value, OUT4, r"fill\(\) returns nothing"),
    ("return-on-the-core", k_ex_calls_early, OUT4,
     r"a `return` under a branch or loop on the core is not supported"),
    ("entry-return", k_ex_entry_return, OUT4, r"the entry kernel returns nothing"),
    ("unbounded-recursion", k_ex_calls_forever, {}, r"kernel calls nest deeper than 32"),
    ("int-for-an-Array", k_ex_array_arg, {}, r"'out' is an Array — pass one of the caller's"),
    ("runtime-for-a-comptime", k_ex_runtime_comptime, OUT4,
     r"runtime value 'n' read in a comptime context"),
    ("table-not-in-the-program", k_ex_table_arg, OUT4, r"not one of the program's tables"),
    ("assign-to-a-parameter", k_ex_calls_assign, OUT4, r"assignment to kernel parameter 'x'"),
]


@pytest.mark.parametrize("case", EXPORT_FAIL_CASES, ids=[c[0] for c in EXPORT_FAIL_CASES])
def test_export_and_call_fail_loud(case, m):
    _, k, kwargs, pattern = case
    with pytest.raises(KernelCompileError, match=pattern) as ei:
        compile_kernel(k, m, **kwargs)
    assert re.search(r"test_lang\.py:\d+", str(ei.value)), f"no file:line in: {ei.value}"


# ── 13. what a library of kernels needs: `~`, a local array, a table in compile-time data ──

@kernel
def tally(f: Array, x: int):
    f[x & 1] += x


def test_bitwise_not(m):
    @kernel
    def k(out: export[Array], x: export[int]):
        out[0] = x & ~7                  # a constant folds: -8
        out[1] = ~x

    c = _body(compile_kernel(k, m, out=Array(2)))
    assert "out[0] = x & (-8);" in c and "out[1] = ~x;" in c


def test_a_local_array_is_plain_storage_of_the_function(m):
    @kernel
    def k(out: export[Array], n: export[int], size: comptime[int]):
        f = [0] * comptime(size)         # not a host-visible Array: no global, not volatile
        for i in range(n):
            tally(f, i)                  # passed by reference, as plain storage
        f[1] += 5
        out[0] = f[0]
        out[1] = f[1]

    prog = compile_kernel(k, m, out=Array(2), size=2)
    c = prog.c_source
    assert "    int32_t f[2];" in c and "f[0] = 0;" in c and "f[1] = 0;" in c
    assert _functions(prog) == ["void tally__0(int32_t *f, int32_t x)"]      # no `volatile`
    assert set(prog.arrays) == {"out"} and "volatile int32_t f" not in c
    out = [0, 0]
    k(out, 5, 2)                         # plain python: a list
    assert out == [0 + 2 + 4, 1 + 3 + 5]


def test_a_table_is_compile_time_data_and_its_handles_say_what_it_is_on_the_core(m):
    """Nothing in the language is about ParamTables: `gate.ch` is a Channel and `gate["x180"]` a
    Slot — ordinary compile-time values that lower themselves where they enter runtime code."""
    gate = _gate_table()

    @kernel
    def k(gate: comptime[ParamTable], out: export[Array], t: export[int]):
        with comptime:
            ch, x180 = gate.ch, gate["x180"]
        init_pulse_params(gate.pulses)  # noqa: F821
        set_freq(ch, gate.freq)  # noqa: F821
        play(ch, x180, t)  # noqa: F821
        out[0] = gate["x180"].id + 1                  # .id is the slot index as a plain int
        out[1] = gate["x90"].amp
        out[2] = x180

    prog = compile_kernel(k, m, tables=dict(gate=gate), out=Array(3))
    c = _body(prog)
    assert "init_pulse_params(RF_CH0, gate, 2);" in c
    assert f"set_freq(RF_CH0, {gate.freq_code(m)});" in c and "play(RF_CH0, 1, t);" in c
    assert "out[0] = 2;" in c and f"out[1] = {gate.pulses['x90'].amp_code()};" in c
    assert "out[2] = 1;" in c
    assert gate.ch == Channel(gate) and gate["x180"] == Slot(gate, "x180")
    assert gate["x180"].id == 1 and list(gate.pulses) == ["x90", "x180"]      # host side, as ever


def test_a_table_in_compile_time_data_is_used_by_its_handles(m):
    """A kernel with no ParamTable parameter is given its tables by name, and reaches them
    through compile-time data — a plan's `(table, carrier)` list here."""
    gate, ro = _gate_table(), _ro_table()

    @kernel
    def k(init: comptime[list], t: export[int]):
        for tbl, carrier in comptime(init):
            init_pulse_params(tbl.pulses)  # noqa: F821
            set_freq(tbl.ch, carrier)  # noqa: F821
        play(init[1][0].ch, 0, t)  # noqa: F821

    prog = compile_kernel(k, m, tables=dict(g=gate, r=ro), init=[(gate, 11), (ro, 22)])
    c = _body(prog)
    assert "init_pulse_params(RF_CH0, g, 2);" in c and "set_freq(RF_CH0, 11);" in c
    assert "init_pulse_params(RF_CH1, r, 1);" in c and "set_freq(RF_CH1, 22);" in c
    assert "play(RF_CH1, 0, t);" in c and list(prog.tables) == ["g", "r"]
    with pytest.raises(KernelCompileError, match="not one of the program's tables"):
        compile_kernel(k, m, tables=dict(g=gate), init=[(gate, 11), (ro, 22)])


@kernel
def k_la_runtime_size(out: export[Array], n: export[int]):
    f = [0] * n
    out[0] = f[0]


@kernel
def k_la_fill(out: export[Array], n: export[int]):
    f = [n] * comptime(2)
    out[0] = f[0]


@kernel
def k_la_empty(out: export[Array]):
    f = [0] * comptime(0)
    out[0] = 1


@kernel
def k_la_ptr(out: export[Array]):
    f = [0] * comptime(2)
    p = ptr(f)  # noqa: F821
    out[0] = p[0]


@kernel
def k_la_as_int(out: export[Array]):
    f = [0] * comptime(2)
    f = 3
    out[0] = f


@kernel
def k_la_resized(out: export[Array]):
    f = [0] * comptime(2)
    f = [0] * comptime(3)
    out[0] = f[0]


@kernel
def k_la_oob(out: export[Array]):
    f = [0] * comptime(2)
    out[0] = f[2]


FEATURE_FAIL_CASES = [
    ("array-size-at-runtime", k_la_runtime_size, OUT4,
     r"the size of a local array is a compile-time"),
    ("array-fill-at-runtime", k_la_fill, OUT4, r"a local array is created as"),
    ("array-of-zero", k_la_empty, OUT4, r"needs at least one element"),
    ("ptr-of-a-local-array", k_la_ptr, OUT4, r"ptr\(\) of the local array 'f'"),
    ("array-assigned-an-int", k_la_as_int, OUT4, r"'f' is an array — assign its elements"),
    ("array-re-created-larger", k_la_resized, OUT4, r"an array of 2 elements, re-created with 3"),
    ("array-constant-index", k_la_oob, OUT4, r"constant index 2 outside array 'f'"),
]


@pytest.mark.parametrize("case", FEATURE_FAIL_CASES, ids=[c[0] for c in FEATURE_FAIL_CASES])
def test_local_array_fail_loud(case, m):
    _, k, kwargs, pattern = case
    with pytest.raises(KernelCompileError, match=pattern) as ei:
        compile_kernel(k, m, **kwargs)
    assert re.search(r"test_lang\.py:\d+", str(ei.value)), f"no file:line in: {ei.value}"


# ── 14. `return` where the compiler can tell the kernel ends; trivial calls leave no call ──

@kernel
def affine(c: comptime[int], terms: comptime[tuple], x: int):
    """c + Σ k·x — and just the literal `c` when there are no terms."""
    if comptime(not terms):
        return c                          # taken at compile time: the rest is not compiled
    acc = c
    for k in comptime(terms):
        acc += k * x
    return acc


@kernel
def maybe(on: comptime[int], out: Array):
    if comptime(not on):
        return
    out[1] = 1


def test_a_taken_return_ends_the_kernel_and_a_constant_call_is_its_constant(m):
    @kernel
    def k(out: export[Array], x: export[int]):
        y = x                                         # one load: `y` is a value in a register
        out[0] = y + affine(7, (), y)                 # the callee compiled to the constant 7
        out[2] = affine(1, (2, 3), y)
        maybe(0, out)                                 # compiled to nothing: no call at all
        maybe(1, out)

    prog = compile_kernel(k, m, out=Array(3))
    c = _body(prog)
    assert "out[0] = y + 7;" in c and "out[2] = affine__0(y);" in c
    assert _functions(prog) == ["int32_t affine__0(int32_t x)",
                                "void maybe__1(volatile int32_t *out)"]
    assert c.count("maybe__") == 1
    out = [0, 0, 0]
    k(out, 5)                                         # the same in plain python
    assert out == [12, 1, 1 + 2 * 5 + 3 * 5]


def test_a_dropped_call_still_evaluates_what_the_core_must_do(m):
    """The call may only vanish if its arguments read nothing: a volatile word passed to a kernel
    that ignores it is still loaded."""
    @kernel
    def k(out: export[Array], x: export[int]):
        out[0] = affine(7, (), x) + affine(7, (), out[1]) + affine(7, (), read_res())  # noqa: F821

    c = compile_kernel(k, m, out=Array(2)).c_source
    assert "out[0] = affine__0(x) + affine__0(out[1]) + affine__0(read_res());" in c
