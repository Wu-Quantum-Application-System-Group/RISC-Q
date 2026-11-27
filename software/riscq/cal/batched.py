"""The one grid kernel: `k_batched` walks a grid of `npts × shots`
readouts — one period per point — and plays a compiled sequence in each. The sequence arrives
as a `Plan` (riscq.cal.sequence.lower): the program of one core as compile-time data, one op per
statement, which the kernels below write down — they decide nothing. Two on-core affine axes
(`a`, `b`, from the export pairs x0/dx0, x1/dx1), four export params (`r0..r3`), and the
compile-time `mode` / `herald` the 14 retired per-experiment kernels carried.

Everything a sequence computes on the core is affine in seven runtime values — the two axes, the
four params and the index of a runtime loop. They live in one local array `v`, in the order of
`sequence.SYMBOLS`, and `lin(e, v)` evaluates a plan's expression `e` over them."""

from riscq.cal.sequence import A, B, K, R0, SYMBOLS, Plan
from riscq.lang import Array, Group, comptime, export, kernel

COUNTS = 0
RAW = 1
IQSUM = 2
NONE = 3        # a core that only carries lines: no readout, no result


@kernel
def lin(e: comptime[tuple], v: Array):
    """A plan's affine expression — `(const, ((i, coef), ...))` — over the runtime values `v`.
    One without terms is its constant, and compiles to that literal."""
    if comptime(not e[1]):
        return e[0]
    x = e[0]
    for i, c in comptime(e[1]):
        x += c * v[i]
    return x


@kernel
def seq_point(seq: comptime[Plan], v: Array):
    """The per-point writes: a swept amplitude / length / carrier lands in its slot."""
    for w in comptime(seq.point):
        x = lin(w.x, v)
        if comptime(w.kind == "amp"):
            set_amp(w.ch, w.slot, x)  # noqa: F821
        elif comptime(w.kind == "dur"):                 # a length axis counts plain batches;
            set_dur(w.ch, w.slot, x << 16)  # noqa: F821  the slot holds the seated word
        elif comptime(w.kind == "dur_word"):
            set_dur(w.ch, w.slot, x)  # noqa: F821
        elif comptime(w.kind == "freq"):
            set_freq(w.ch, x)  # noqa: F821
        elif comptime(w.kind == "freq4"):               # the demod of a retuned readout
            set_freq(w.ch, (4 * (x >> 16)) << 16)  # noqa: F821


@kernel
def block(ops: comptime[tuple], f: Array, v: Array, t_ro: int):
    """One block of a shot: each op of the plan is one statement here, in order, on the frames
    `f` (sequence.Op says which). A runtime loop or branch of the sequence is a loop or branch
    around the same kernel on its body."""
    for op in comptime(ops):
        if comptime(op.kind == "play"):
            play(op.ch, op.slot, t_ro + lin(op.x, v))  # noqa: F821
        elif comptime(op.kind == "start"):
            set_start(op.ch, t_ro + lin(op.x, v))  # noqa: F821
        elif comptime(op.kind == "freq"):
            set_freq(op.ch, lin(op.x, v))  # noqa: F821
        elif comptime(op.kind == "fire"):
            fire(op.ch, op.slot)  # noqa: F821
        elif comptime(op.kind == "offset"):
            set_phase_offset(op.ch, f[op.frame] + lin(op.x, v))  # noqa: F821
        elif comptime(op.kind == "frame"):
            f[op.frame] += lin(op.x, v)
        elif comptime(op.kind == "hold"):
            hold_puts_until(t_ro + lin(op.x, v))  # noqa: F821
        elif comptime(op.kind == "wait"):
            wait_until(t_ro + lin(op.x, v))  # noqa: F821
        elif comptime(op.kind == "for"):
            for j in range(lin(op.x, v)):
                v[K] = j
                block(op.body, f, v, t_ro)
        elif comptime(op.kind == "if"):
            if lin(op.x, v):
                block(op.body, f, v, t_ro)
        elif comptime(op.kind == "ifres"):
            if read_res():  # noqa: F821
                block(op.body, f, v, t_ro)


@kernel
def seq_shot(seq: comptime[Plan], v: Array, t_ro: int):
    """One shot of the sequence, ending SEP before the readout at `t_ro`."""
    f = [0] * comptime(seq.frames)      # R6: one frame per (channel, carrier), from 0 each shot
    block(seq.shot, f, v, t_ro)


@kernel
def seq_meas(seq: comptime[Plan], v: Array, t: int):
    """R8: this core's readout at `t` — the drive, and the demod window `delay` after it.
    Nothing on a core that does not read out."""
    if comptime(seq.ro is not None):
        play(seq.ro, 0, t)  # noqa: F821
        play(seq.demod, 0, t + lin(seq.delay, v))  # noqa: F821


@kernel
def record(mode: comptime[int], herald: comptime[int], out: Array, sh: int, i: int, k: int):
    """One shot's result into `out`, at point `i`. COUNTS adds the hardware res bit (heralded:
    interleaved (count, kept) pairs); RAW writes the shot's IQ at the cursor `k`; IQSUM adds the
    IQ integrals (>> sh); NONE takes nothing. Returns the cursor for the next shot."""
    if comptime(mode == COUNTS):
        if comptime(herald == 1):
            out[2 * i] = out[2 * i] + read_res()  # noqa: F821
            out[2 * i + 1] = out[2 * i + 1] + 1  # noqa: F821
        else:
            out[i] += read_res()  # noqa: F821
    elif comptime(mode == RAW):
        read_res()  # noqa: F821
        out[k] = read_real()  # noqa: F821
        out[k + 1] = read_imag()  # noqa: F821
        return k + 2
    elif comptime(mode == IQSUM):
        read_res()  # noqa: F821
        out[2 * i] += read_real() >> sh  # noqa: F821
        out[2 * i + 1] += read_imag() >> sh  # noqa: F821
    return k


@kernel
def k_batched(grp: comptime[Group], seq: comptime[Plan], out: export[Array],
              mode: comptime[int], herald: comptime[int], npts: export[int],
              shots: export[int], period: export[int], hoff: export[int], sh: export[int],
              x0: export[int], dx0: export[int], x1: export[int], dx1: export[int],
              r0: export[int], r1: export[int], r2: export[int], r3: export[int]):
    """One batched sweep: `npts` points × `shots` shots on a grid whose idle head is the relax
    reset. `period` is the longest point's; a point whose axis makes the sequence
    shorter runs on `period − slack` (a multiple of 8 less, so the readout keeps its demod-LO
    phase) with the herald read moved by the same amount, so the idle head is the same at every
    point and a delay sweep does not wait for its longest delay at every point. `mode` is what
    `record` takes of each shot — COUNTS, RAW, IQSUM, or NONE (a non-reading core plays only and
    stays on the grid).

    The grid starts from the put network's barrier release: `grp` is
    the experiment's cores, and every member reads the SAME released time, so the cores' grids are
    aligned exactly — a per-core `now() + period` carried each core's own preamble time, measured
    at up to 23 batches between the two lines of a CZ. A one-core experiment is a
    one-member group.

    `seq`, `mode` and `herald` are comptime: they pick which statements exist, and every `if` on
    them is decided by the compiler. The other parameters are `export`: named words of RAM the
    host writes — the experiment pins the ones it does not sweep (`npts`, `shots`, `period`, an
    unused axis), which makes them literals.

    The export words are copied into `v` ONCE: every read of one is a volatile load, which would
    sit in the shot path otherwise, and after a herald read the first drive is posted with only
    LEAD + POST_MARGIN to spare (base.herald_offset), which a few extra RAM loads use up — and a
    late fire plays with the PREVIOUS pulse's parameters (docs/soc/SOC_TIPS.md §5)."""
    for tbl, carrier in comptime(seq.init):
        init_pulse_params(tbl.pulses)  # noqa: F821
        set_freq(tbl.ch, carrier)  # noqa: F821
    t_ro = barrier(grp)  # noqa: F821
    v = [0] * comptime(len(SYMBOLS))
    v[A] = x0
    v[B] = x1
    v[R0] = r0
    v[R0 + 1] = r1
    v[R0 + 2] = r2
    v[R0 + 3] = r3
    k = 0                                               # RAW's cursor into `out`
    for i in range(npts):
        seq_point(seq, v)
        if comptime(seq.slack is None):
            q = 0
        else:
            q = lin(seq.slack, v) & ~7                  # R9: what this point gives back
        per = period - q
        ho = hoff - q
        for s in range(shots):
            t_ro = t_ro + per  # noqa: F821
            if comptime(herald == 1):
                seq_meas(seq, v, t_ro - ho)
                wait_until(t_ro - ho + seq.tail)  # noqa: F821
                h = read_res()  # noqa: F821
            else:
                h = 0
            if h == 0:
                seq_shot(seq, v, t_ro)
                seq_meas(seq, v, t_ro)
                wait_until(t_ro + seq.tail)  # noqa: F821
                k = record(mode, herald, out, sh, i, k)
        v[A] += dx0
        v[B] += dx1
