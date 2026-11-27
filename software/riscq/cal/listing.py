"""A plan as text. A plan is one core's program as data — one op
per statement the kernels of riscq.cal.batched write — so its listing IS that program, with the
names of channels and gates where the kernel has handles. It is how a calibration is read
before it runs: `print(cal.show(m))`."""

from riscq.cal.batched import COUNTS, IQSUM, NONE, RAW
from riscq.cal.sequence import SYMBOLS, Op, Plan

_MODE = {COUNTS: "counts", RAW: "the IQ of every shot", IQSUM: "the IQ summed per point",
         NONE: "no readout"}
_PAD = "    "


def expr(e: tuple, lead: str = "") -> str:
    """A plan's expression `(const, ((i, coef), ...))` after `lead`: `t_ro-a-16`, `f0+b`, `a`."""
    const, terms = e
    s = lead
    for i, c in terms:
        s += ("-" if c < 0 else "+" if s else "") + (f"{abs(c)}*" if abs(c) != 1 else "") \
            + SYMBOLS[i]
    if const or not s:
        s += f"{const:+d}" if s else str(const)
    return s


def listing(plan: Plan, m, core: int, run: dict | None = None) -> str:
    """`plan` as the statements `core` executes. `run` is k_batched's bindings (npts, shots,
    period, mode, herald), for the heading. `a`, `b` are the swept axes, `r0..r3` the params a
    rerun rewrites, `k` a loop's index, `f0..` the shot's frames, `t_ro` the readout's start."""
    def ch(c) -> str:
        return m.channel(c.table.channel, core).name

    def slot(op: Op) -> str:
        return f"{ch(op.ch)}, {list(op.ch.table.pulses)[op.slot]}"

    text = {
        "play": lambda op: f"play({slot(op)}, {expr(op.x, 't_ro')})",
        "fire": lambda op: f"fire({slot(op)})",
        "start": lambda op: f"set_start({ch(op.ch)}, {expr(op.x, 't_ro')})",
        "freq": lambda op: f"set_freq({ch(op.ch)}, {expr(op.x)})",
        "freq4": lambda op: f"set_freq({ch(op.ch)}, 4 x the readout's {expr(op.x)})",
        "offset": lambda op: f"set_phase_offset({ch(op.ch)}, {expr(op.x, f'f{op.frame}')})",
        "frame": lambda op: f"f{op.frame} += {expr(op.x)}",
        "hold": lambda op: f"hold_puts_until({expr(op.x, 't_ro')})",
        "wait": lambda op: f"wait_until({expr(op.x, 't_ro')})",
        "amp": lambda op: f"set_amp({slot(op)}, {expr(op.x)})",
        "dur": lambda op: f"set_dur({slot(op)}, {expr(op.x)} batches)",
        "dur_word": lambda op: f"set_dur({slot(op)}, {expr(op.x)})",
        "for": lambda op: f"for k in range({expr(op.x)}):",
        "if": lambda op: f"if {expr(op.x)}:",
        "ifres": lambda op: "if read_res():",
    }

    def lines(ops, pad) -> list:
        out = []
        for op in ops:
            out.append(pad + text[op.kind](op))
            out += lines(op.body, pad + _PAD)
        return out

    head = f"{plan.label or 'plan'}, core {core}"
    if run is not None:
        head += (f": {run['npts']} points x {run['shots']} shots, a readout every "
                 f"{run['period']} batches, {_MODE[run['mode']]}"
                 + (", heralded" if run["herald"] else ""))
    out = [head, "  once:"]
    for table, carrier in plan.init:
        out.append(f"{_PAD}init_pulse_params({ch(table.ch)}: {', '.join(table.pulses)}); "
                   f"set_freq({ch(table.ch)}, {carrier})")
    if plan.point or plan.slack is not None:
        out += ["  every point:"] + lines(plan.point, _PAD)
    if plan.slack is not None:
        out.append(f"{_PAD}the period is shorter by ({expr(plan.slack)}) & ~7")
    out.append("  every shot:")
    if run is not None and run["herald"]:
        out.append(f"{_PAD}the readout below at t_ro-{run['hoff']} first; the shot is skipped "
                   f"unless it found |0>")
    out += lines(plan.shot, _PAD)
    if plan.ro is not None:
        ro, demod = Op("play", ch=plan.ro, x=(0, ())), Op("play", ch=plan.demod, x=plan.delay)
        out += lines((ro, demod), _PAD) + [f"{_PAD}wait_until(t_ro+{plan.tail}), then the result"]
    return "\n".join(out)
