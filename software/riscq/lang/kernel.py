"""The @kernel front end.

`@kernel` captures a python function; `compile_kernel` parses its source with `ast`, runs the
compile-time parts on the host, places the program's ParamTables (pulse-table slots +
envelope-RAM addresses), type-checks the int32/ptr subset, emits C via backend_c, and delegates
C -> binary to riscq.build.compile_c. Everything outside the supported subset raises
KernelCompileError with file:line and the offending source line.

A compile-time value enters runtime code as an int32 literal — or, if it is an `OnCore` object,
as whatever it says it is there. That is all the language knows of a ParamTable: `gate.ch` is a
`Channel`, `gate["x90"]` a `Slot`, and each lowers itself.

Two stages, one marker. Everything compile-time carries the word `comptime`:
a `comptime[T]` parameter, a `with comptime:` block, an `if comptime(...)` the compiler decides
(the dead arm is skipped BEFORE ParamTable resolution, so it may reference tables unbound on this
specialization) and a `for ... in comptime(...)` it unrolls. Everything else is code for the core:
a bare `if` is always a branch there, a bare `for` always a loop — whatever the caller happened to
bind.

Every parameter says who supplies it: `comptime[T]` the compiler, `export[int]` /
`export[Array]` the host — a named global of the program, an entry kernel's only runtime
parameters — and a bare `int` / `Array` the calling kernel. A kernel calls another by name; the
callee is compiled as its own always-inlined C function for that call.
"""

from __future__ import annotations

import ast
import inspect
import operator
import textwrap
from dataclasses import dataclass
from pathlib import Path

from riscq import build
from riscq.lang import backend_c, ir
from riscq.map import ChannelInfo, SocMap
from riscq.pulses import EnvelopeAllocator, Pulse, units

# a ParamTable pulse's design-time fields (gate["x90"].amp), by rq_slot tuple position
_SLOT_FIELD_IDX = {"phase": 0, "amp": 1, "env": 2, "dur": 3}
_INT32_MIN, _INT32_MAX = -(1 << 31), (1 << 31) - 1

_BINOPS = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.FloorDiv: "//", ast.Mod: "%",
           ast.LShift: "<<", ast.RShift: ">>", ast.BitAnd: "&", ast.BitOr: "|",
           ast.BitXor: "^"}
_CMPOPS = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=", ast.Eq: "==",
           ast.NotEq: "!="}
_CMP_STRS = set(_CMPOPS.values())


class KernelCompileError(Exception):
    """A kernel-language violation; the message carries file:line + the offending source."""


class OnCore:
    """A compile-time object that IS something on the core. Where one enters
    runtime code the compiler asks it what: `lower(fe, node)` returns the C expression — or, for
    a call argument, a tuple of them. The language knows no particular one."""

    def lower(self, fe, node):
        raise NotImplementedError


class _Lowered(OnCore):
    """An `OnCore` value given by a function of the compilation — a code that exists only once
    its table is placed in a program (`table.freq`, `table["x90"].env`)."""

    def __init__(self, fn):
        self._fn = fn

    def lower(self, fe, node):
        return self._fn(fe, node)


class _Pulses(dict, OnCore):
    """`table.pulses`: the name -> Pulse dict. As a call argument it is the whole table —
    `init_pulse_params(gate.pulses)` is `init_pulse_params(RF_CHi, gate, n)` in C."""

    def __init__(self, table, pulses):
        super().__init__(pulses)
        self.table = table

    def lower(self, fe, node):
        rt = fe._live(node, self.table)
        return ir.Const(rt.base, rt.cname), ir.TableRef(rt.name), ir.Const(rt.count)


class ParamTable:
    """A per-channel pulse table: binds a logical RF channel, its carrier, and a
    named, ORDERED set of Pulses ("gates"). One of a program's tables
    (compile_kernel(tables=dict(name=table)), which also binds the kernel's `comptime[ParamTable]`
    parameter of that name); dict insertion order fixes the slot assignment (`"x90"` -> slot 0).
    A Pulse carries no channel/slot — it belongs to its table.

    `channel` is a `SocMap` ChannelInfo (resolved by name: `m.channel_named("gate", core)`) or the
    bare index it carries. `.channel` is always the int index; `.core` is the core the ChannelInfo
    came from, or None for a bare index — compile_kernel refuses a table from another core.

    In a kernel a table is compile-time data, and what it is on the core is said by a handle:
    `gate.ch` (the channel), `gate["x90"]` (a slot; `.id` its index, `.amp` / `.phase` / `.env` /
    `.dur` its design-time codes), `gate.freq` (the carrier word), `gate.pulses` (the whole table,
    as a call argument), `gate.sink` (the channel's event sink)."""

    def __init__(self, channel: int | ChannelInfo, freq_hz: float, pulses: dict[str, Pulse]):
        if isinstance(channel, ChannelInfo):
            self.core: int | None = channel.core     # the core this table was resolved on
            channel = channel.index
        elif isinstance(channel, int) and not isinstance(channel, bool):
            self.core = None                          # a bare index belongs to no particular core
        else:
            raise ValueError(f"ParamTable channel must be an int or a ChannelInfo, got {channel!r}")
        if not pulses:
            raise ValueError("ParamTable needs at least one pulse")
        for name, p in pulses.items():
            if not isinstance(p, Pulse):
                raise ValueError(f"pulse {name!r} must be a riscq.pulses.Pulse, "
                                 f"got {type(p).__name__}")
            if p.freq_hz is not None and p.freq_hz != freq_hz:   # one NCO per channel
                raise ValueError(f"pulse {name!r} freq_hz {p.freq_hz} != table carrier {freq_hz}")
        self.channel = channel
        self.freq_hz = freq_hz
        self.pulses = _Pulses(self, pulses)

    def slot_of(self, name: str) -> int:
        """The slot index of a named pulse (dict insertion order) — the same map the host uses to
        fill a data-driven `slots` array."""
        if name not in self.pulses:
            raise KeyError(f"no gate {name!r} in this table (have {list(self.pulses)})")
        return list(self.pulses).index(name)

    def freq_code(self, m: SocMap) -> int:
        """The table carrier's frequency code (what `gate.freq` is on the core)."""
        return units.freq_to_code(self.freq_hz, m.params)

    @property
    def ch(self) -> "Channel":
        """The channel this table programs: the first argument of `play`, `set_amp`, `set_freq`."""
        return Channel(self)

    def __getitem__(self, name: str) -> "Slot":
        self.slot_of(name)                            # a KeyError names the gates there are
        return Slot(self, name)

    @property
    def freq(self) -> OnCore:
        """The carrier, as the seated register word (units.freq_to_code): it loads in
        one `lui`, and `set_freq(gate.ch, gate.freq)` emits it raw."""
        return _Lowered(lambda fe, node: ir.Const(fe._live(node, self).carrier_code))

    @property
    def sink(self) -> OnCore:
        """The event sink of a channel that reports (`pop_event(ttl.sink)`)."""
        def lower(fe, node):
            fe._live(node, self)
            chname = fe.m.channel(self.channel, fe.core).name
            sinks = {name: base for name, _, base in fe.m.sinks(fe.core)}
            if chname not in sinks:
                fe._err(node, f"channel {chname!r} reports no events — it has no sink")
            return ir.Const(sinks[chname], f"RQ_SINK_{chname.upper()}")
        return _Lowered(lower)


@dataclass(frozen=True)
class Channel(OnCore):
    """`table.ch`: the channel a table programs. On the core it is the channel's RF sub-window
    base — the header's RF_CHi."""

    table: ParamTable

    def lower(self, fe, node):
        rt = fe._live(node, self.table)
        return ir.Const(rt.base, rt.cname)


def _slot_code(field: str):
    def get(self) -> OnCore:
        def lower(fe, node):
            rt = fe._live(node, self.table)
            return ir.Const(rt.slot_codes[self.id][_SLOT_FIELD_IDX[field]])
        return _Lowered(lower)
    return property(get)


@dataclass(frozen=True)
class Slot(OnCore):
    """`table["x90"]`: one pulse of a table. On the core it is the slot index (`.id`, as a plain
    int for compile-time arithmetic); `.phase` / `.amp` / `.env` / `.dur` are its design-time
    codes and `.freq` its table's carrier word."""

    table: ParamTable
    name: str

    @property
    def id(self) -> int:
        return self.table.slot_of(self.name)

    def lower(self, fe, node):
        fe._live(node, self.table)
        return ir.Const(self.id)

    phase, amp, env, dur = (_slot_code(f) for f in _SLOT_FIELD_IDX)
    freq = property(lambda self: self.table.freq)


class DioTable(ParamTable):
    """A timed-DIO channel's slot table: `entries` maps a name to
    `(mask, value, dur_batches)` — the fired entry sets the masked output lines to `value` at its
    scheduled batch and holds `dur` (>= 2 when another entry follows). Bound and played exactly like a
    ParamTable (`init_pulse_params(ttl.pulses)`, `play(ttl.ch, ttl["on"], t)`); `ttl.sink` is the
    channel's event-sink base (`pop_event(ttl.sink)` reads an input-edge event)."""

    def __init__(self, channel: int | ChannelInfo, entries: dict[str, tuple[int, int, int]]):
        if isinstance(channel, ChannelInfo):
            self.core = channel.core
            channel = channel.index
        elif isinstance(channel, int) and not isinstance(channel, bool):
            self.core = None
        else:
            raise ValueError(f"DioTable channel must be an int or a ChannelInfo, got {channel!r}")
        if not entries:
            raise ValueError("DioTable needs at least one entry")
        for name, e in entries.items():
            if len(e) != 3 or not all(isinstance(x, int) for x in e):
                raise ValueError(f"entry {name!r} must be (mask, value, dur_batches) ints, got {e!r}")
            mask, value, dur = e
            if not (0 <= mask <= 0xFFFF and 0 <= value <= 0xFFFF and 1 <= dur <= 0xFFFF):
                raise ValueError(f"entry {name!r}: mask/value are 16-bit, dur in [1, 65535]")
        self.channel = channel
        self.freq_hz = 0.0
        self.pulses = _Pulses(self, entries)


class Group:
    """A cross-core group: one shared 32-bit word every core holds as
    `board[id]`, and the counted barrier of the same `id`. `members` are core indices in slot order —
    a member's slot is its position, so `publish(g, bit)` on core `q` sets bit `members.index(q)` and
    `remote(g, q)` reads it back; `barrier(g)` arrives at barrier `id` with `count = len(members)` and
    returns the released time. Bind it: `compile_kernel(..., pair=Group([q0, q1], id=0))`."""

    def __init__(self, members, id: int = 0):
        self.members = [int(q) for q in members]
        if len(set(self.members)) != len(self.members):
            raise ValueError(f"Group members must be distinct, got {self.members}")
        if not 0 <= id < 4:
            raise ValueError(f"Group id {id} out of range (RQ_GROUPS = 4)")
        self.id = int(id)

    def slot_of(self, core: int) -> int:
        return self.members.index(core)


class Mailbox:
    """A one-sender signal mailbox: `sender` may `signal(m, x)`, `receiver`
    may `wait_signal(m)` (halting, consume-on-read); `index` picks the receiver's mailbox register
    (`RQ_INBOX_MAILBOX0 + index·0x20`). The address says who sent it, so a kernel that signals from
    the wrong core is a compile error."""

    def __init__(self, sender: int, receiver: int, index: int = 0, receiver_board: int = 0):
        if not 0 <= index < 2:
            raise ValueError(f"Mailbox index {index} out of range (RQ_MAILBOX_NUM = 2)")
        self.sender, self.receiver, self.index = int(sender), int(receiver), int(index)
        self.receiver_board = int(receiver_board)     # the receiver's board (multi-board systems)


class Array:
    """Parameter annotation AND size binding: `counts: export[Array]` in the entry kernel's
    signature (a bare `counts: Array` in a called kernel's — the caller's array, by reference),
    `compile_kernel(k, counts=Array(31))` to size the on-core int32 buffer. `input=True` marks a
    host-preloaded buffer (a slot/time schedule) — it lands in .data instead of .bss so the host
    write survives boot; a plain (output) Array stays in .bss.

    `host=True` puts an OUTPUT array in the core's write-only host window instead of RAM:
    the kernel body is identical — `out[k] = ...` is a plain volatile store
    either way — but the store lands in PS DDR4, so the array is not bounded by the 16 KB unified
    I+D RAM (2 M shots per core per run instead of ~1k). The placement is a call-site choice; no
    kernel changes."""

    def __init__(self, n: int, input: bool = False, host: bool = False):
        if not isinstance(n, int) or isinstance(n, bool) or n <= 0:
            raise ValueError(f"Array size must be a positive int, got {n!r}")
        if input and host:
            raise ValueError("Array(input=True, host=True) is not possible — the host window is "
                             "write-only, so a host-preloaded input cannot live there")
        self.n = n
        self.input = bool(input)
        self.host = bool(host)


class Comptime:
    """A `comptime[T]` parameter annotation: a compile-time value of type `T`, bound in
    compile_kernel."""

    def __init__(self, ty):
        self.ty = ty


class _ComptimeMarker:
    """`comptime` — the one word that marks compile-time things in a kernel:

        mode: comptime[int]             a parameter bound when compiling (any python object)
        with comptime: ...              statements the HOST runs while compiling — plain python
        if comptime(mode == RAW): ...   a branch the compiler decides; only the live arm is compiled
        for g in comptime(gates): ...   a loop the compiler unrolls; the body is emitted per item
        comptime(expr)                  an expression the host evaluates; only an int crosses

    In plain python it is inert (an identity call, a no-op context), so a kernel still runs as its
    own golden model."""

    def __getitem__(self, ty) -> Comptime:
        return Comptime(ty)

    def __call__(self, value):
        return value

    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


comptime = _ComptimeMarker()


class Export:
    """An `export[int]` / `export[Array]` parameter annotation."""

    def __init__(self, ty):
        self.ty = ty


class _ExportMarker:
    """`export` — marks a parameter the HOST supplies: a named global of the
    program, found by name in its symbol table.

        shots: export[int]      a word of RAM the host writes before a run (every read is a load)
        out: export[Array]      an array the host preloads or reads back

    Only an entry kernel — the one given to compile_kernel — has them; binding an `export[int]`
    there pins it to a literal. A bare `int` / `Array` is what a CALLING kernel passes."""

    def __getitem__(self, ty) -> Export:
        return Export(ty)


export = _ExportMarker()

# A kernel call is expanded while compiling, so a call cycle is only ended by an `if comptime`;
# this bounds the ones that are not (well inside python's own recursion limit).
_MAX_CALL_DEPTH = 32


class Kernel:
    """The @kernel wrapper: stays callable as plain python (host-side golden interpretation)
    and hands its source to compile_kernel — as the entry kernel, or as one another kernel
    calls."""

    def __init__(self, fn):
        self.fn = fn
        self.__name__ = fn.__name__
        self.__doc__ = fn.__doc__

    def __call__(self, *args, **kwargs):
        return self.fn(*args, **kwargs)


def kernel(fn) -> Kernel:
    return Kernel(fn)


@dataclass
class _RTable:
    """A ParamTable resolved on this specialization: the channel it folds to (base/cname), the
    per-slot design-time codes, and its carrier code."""

    name: str          # the C .data symbol / kernel parameter name
    table: ParamTable
    cname: str         # channel macro RF_CHi
    base: int          # channel RF sub-window base
    count: int         # number of slots (= len(pulses))
    carrier_code: int
    slot_codes: list   # [(phase, amp, env, dur), ...] in dict order


def compile_kernel(k: Kernel, soc_map: SocMap, tables: dict[str, ParamTable] | None = None,
                   include=(), core: int = 0, **bindings) -> build.Program:
    """Compile one specialization of `k` for `core`: python -> IR -> C -> flat image.

    `core` picks the core whose channel geometry (`soc_map.channel(index, core)`) and header
    (`soc_map.gen_header(core)`) the program is compiled against, and is the value of the kernel's
    own `core: comptime[int]` parameter where it has one (`if comptime(core == 1): ...`). A bound
    ParamTable resolved on a DIFFERENT core is an error.

    `tables` are the program's ParamTables, by the name the host retunes them by; one named
    like a `comptime[ParamTable]` parameter binds it (a table reached only from a dead branch
    needs no binding). A kernel with NO ParamTable parameter reaches its tables through
    compile-time data (a plan's channels); every table is emitted into the Program.
    `include` lists user headers (file paths), #included after riscq.h and hashed into the
    build-cache key; `bindings` bind the comptime[...]
    parameters (any python object), pin `export[int]` parameters to a literal (still runtime
    values), and size `export[Array]` parameters (`counts=Array(31)`). `k` is the ENTRY kernel:
    its runtime parameters are all `export[...]`; the kernels it calls are compiled into the same
    program. Returns a Program carrying the
    params layout, the array table, the per-channel envelope images, and each live table's slot
    codes for riscq.run to upload."""
    fe = _FrontEnd(k, soc_map, dict(tables or {}), dict(bindings), int(core))
    kir = fe.compile()
    extra_headers = {}
    for inc in include:
        kir.includes.append(Path(inc).name)
        extra_headers[Path(inc).name] = Path(inc).read_text()
    c_source = backend_c.emit(kir)
    image = build.compile_c(c_source, soc_map, extra_headers=extra_headers or None, core=fe.core)
    params: dict[str, int | None] = {name: None for name in kir.params}
    envelopes = {ch: alloc.image() for ch, alloc in fe.allocs.items() if alloc.image()}
    prog_tables = {t.name: list(t.slot_codes) for t in kir.tables}
    return build.Program(image, params=params, arrays=dict(kir.arrays), envelopes=envelopes,
                         tables=prog_tables, c_source=c_source, bindings=dict(fe.bound),
                         host_arrays=dict(kir.host_arrays), core=fe.core)


def _pure(e) -> bool:
    """No call and no memory read: dropping the expression changes nothing the core does."""
    if isinstance(e, (ir.Const, ir.Var, ir.ArrayRef)):
        return True
    if isinstance(e, ir.Param):
        return e.value is not None
    if isinstance(e, ir.BinOp):
        return _pure(e.lhs) and _pure(e.rhs)
    return isinstance(e, (ir.Not, ir.Inv)) and _pure(e.operand)


def _wrap32(v: int) -> int:
    return (v + (1 << 31)) % (1 << 32) - (1 << 31)


_XCORE_OPS = ("publish", "remote", "barrier", "signal", "wait_signal")


class _FrontEnd:
    def __init__(self, k: Kernel, soc_map: SocMap, tables: dict, bindings: dict, core: int,
                 parent: "_FrontEnd | None" = None):
        """One kernel being compiled: the entry (`parent` None, parameters bound from
        compile_kernel's `bindings`) or a kernel called from `parent` (bound from the call)."""
        if not isinstance(k, Kernel):
            raise KernelCompileError(
                f"compile_kernel needs an @kernel function, got {type(k).__name__}")
        self.fn = k.fn
        self.m = soc_map
        self.core = core              # the core this specialization is compiled for
        self.tables = tables          # name -> ParamTable, from tables= (the ENTRY's names)
        self.bindings = bindings
        self.parent = parent
        self.depth = 0 if parent is None else parent.depth + 1

        self.file = inspect.getsourcefile(self.fn) or "<unknown>"
        self._src_lines, self._first_line = inspect.getsourcelines(self.fn)
        tree = ast.parse(textwrap.dedent("".join(self._src_lines)))
        ast.increment_lineno(tree, self._first_line - 1)
        self.fdef = tree.body[0]

        # parameter classification (filled by _classify_params)
        self.bound: dict = {}             # every bound value, for Program.bindings
        self.uparams: list[str] = []      # export[int], unbound: a host-written word of RAM
        self.pinned: dict[str, int] = {}  # export[int], bound: its literal — still a RUNTIME value
        self.args: dict[str, str] = {}    # a called kernel's C parameters: name -> "int" | "ptr"
        self.origin: dict = {}            # passed-through comptime parameter -> the entry's name
        self.cparams: dict = {}           # comptime[T] parameter -> T (bound or not)
        self.cenv: dict = {}              # comptime name -> value: bound comptime params + locals
        self.arrays: dict[str, int] = {}
        self.xcore_params: dict = {}      # comptime[Group|Mailbox] parameter -> its type
        self.xcore = {}   # Group / Mailbox bindings by parameter name
        self._loops: list[str] = []       # enclosing loops, innermost last: "core" | "unrolled"
        self._runtime = 0                 # depth of enclosing branches / loops ON THE CORE
        self._ret = None                  # (value | None, line) once a `return` has been taken
        self.local_arrays: dict[str, int] = {}   # `f = [0] * comptime(n)`: declared here
        self.plain: set[str] = set()             # arrays that are plain (not volatile) storage
        self.input_arrays: set[str] = set()
        self.host_arrays: set[str] = set()
        self.table_params: list[str] = []
        self.param_names: set[str] = set()

        self.locals: dict[str, str] = {}         # name -> "int" | "ptr"
        # what the whole program shares: a called kernel works on its entry's
        self.allocs: dict[int, EnvelopeAllocator] = {}   # channel index -> allocator
        self._resolved: dict[str, _RTable] = {}          # live tables, resolution order
        self._channel_used: dict[int, str] = {}          # channel index -> table name
        self.functions: list[ir.Function] = []           # the called kernels, callee first
        self._same: dict[str, ir.Function] = {}          # ... by their code (compile_function)
        if parent is not None:
            self.allocs, self._resolved = parent.allocs, parent._resolved
            self._channel_used, self.functions = parent._channel_used, parent.functions
            self._same = parent._same

    # ── driver ──

    def compile_function(self) -> ir.Function:
        """This kernel as a called one (parameters already bound by `_bind_call`): its body and
        the value it returns. Not yet part of the program — `_emit` adds it."""
        body = self._block(self.fdef.body, drop_docstring=True)
        ret, ret_line = self._ret or (None, 0)
        return ir.Function(name="", kernel=self.fdef.name, src_file=self.file,
                           def_line=self.fdef.lineno, params=list(self.args.items()),
                           locals=dict(self.locals), body=body, ret=ret, ret_line=ret_line,
                           local_arrays=dict(self.local_arrays))

    def _emit(self, fn: ir.Function) -> ir.Function:
        """Add a compiled callee to the program. Two calls that compiled to the same code share
        one function — compared on the RESULT, so it holds whatever the compile-time arguments
        were (or how they changed in between)."""
        code = repr(fn)                               # its name is not set yet
        if code not in self._same:
            fn.name = f"{fn.kernel}__{len(self.functions)}"
            self.functions.append(fn)
            self._same[code] = fn
        return self._same[code]

    def compile(self) -> ir.KernelIR:
        self._classify_params()
        body = self._block(self.fdef.body, drop_docstring=True)
        for tname in self.tables:            # bound but unreferenced tables are emitted too
            self._resolve_named(self.fdef, tname)
        tables = [ir.Table(rt.name, rt.cname, rt.count, rt.carrier_code, list(rt.slot_codes))
                  for rt in self._resolved.values()]
        return ir.KernelIR(
            name=self.fdef.name, src_file=self.file, def_line=self.fdef.lineno,
            params=list(self.uparams),
            arrays={n: s for n, s in self.arrays.items() if n not in self.local_arrays},
            input_arrays=set(self.input_arrays), host_arrays=self._host_offsets(),
            locals=dict(self.locals), local_arrays=dict(self.local_arrays),
            tables=tables, body=body, functions=list(self.functions))

    def _host_offsets(self) -> dict:
        """Host-window arrays packed from offset 0 in declaration order: name -> (byte offset, n).
        Every core has its own 16 MB slice, so the offsets are the same on every core and the
        funnel adds `core << 24`."""
        out, off = {}, 0
        for name, n in self.arrays.items():
            if name in self.host_arrays:
                out[name] = (off, n)
                off += 4 * n
        if off > self.m.HOSTWIN_BYTES:
            self._err(self.fdef, f"host-window arrays need {off} B, window is "
                                 f"{self.m.HOSTWIN_BYTES} B per core")
        return out

    def _err(self, node, msg):
        """`node` is an AST node, or a bare line number (a host exception's traceback line)."""
        line = node if isinstance(node, int) else getattr(node, "lineno", None) or self.fdef.lineno
        i = line - self._first_line
        text = self._src_lines[i].strip() if 0 <= i < len(self._src_lines) else ""
        raise KernelCompileError(f"{self.file}:{line}: {msg}\n    {text}")

    # ── parameters and bindings ──

    def _signature(self):
        """(the parameters' ast nodes, their evaluated annotations)."""
        a = self.fdef.args
        if a.posonlyargs or a.kwonlyargs or a.vararg or a.kwarg or a.defaults:
            self._err(self.fdef,
                      "kernel parameters must be plain positional names without defaults")
        for arg in a.args:
            if arg.arg.startswith("__rq_"):
                self._err(arg, f"parameter name {arg.arg!r} uses the reserved '__rq_' prefix")
        return a.args, inspect.get_annotations(self.fn, eval_str=True)

    def _bad_annotation(self, arg, ann):
        name = arg.arg
        if ann in (ParamTable, DioTable, Group, Mailbox):
            self._err(arg, f"a {ann.__name__} is a compile-time parameter — annotate "
                           f"{name!r} comptime[{ann.__name__}]")
        self._err(arg, f"parameter {name!r} must be annotated comptime[...] (the compiler's), "
                       f"export[int] / export[Array] (the host's, entry kernel only), or a bare "
                       f"int / Array (passed by the calling kernel)")

    def _classify_params(self):
        """The ENTRY kernel's parameters, bound from compile_kernel: each is the compiler's
        (comptime[...]) or the host's (export[...]). A bare `int` / `Array` is a value from a
        calling kernel, and the entry has none."""
        args, anns = self._signature()
        for arg in args:
            name = arg.arg
            ann = anns.get(name)
            if isinstance(ann, Comptime):
                self._comptime_param(arg, name, ann.ty)
            elif isinstance(ann, Export):
                self._export_param(arg, name, ann.ty)
            elif ann is int or ann is Array:
                what = "'core' is the compile target — annotate it comptime[int]" \
                    if name == "core" and ann is int else \
                    f"annotate it export[{ann.__name__}] (the host's, by name) or comptime[...]"
                self._err(arg, f"parameter {name!r} is a bare {ann.__name__} — what a CALLING "
                               f"kernel passes — and the entry kernel has no caller: {what}")
            else:
                self._bad_annotation(arg, ann)
        self.param_names = set(self.pinned) | set(self.uparams) | set(self.arrays) \
            | set(self.table_params) | set(self.xcore_params) | set(self.cparams)
        self.bound = {**{n: v for n, v in self.cenv.items() if n not in self.table_params},
                      **self.pinned}
        if self.bindings:
            self._err(self.fdef, f"bindings for unknown parameters: {sorted(self.bindings)}")
        bad_tables = set(self.tables) - set(self.table_params)
        if bad_tables and self.table_params:
            self._err(self.fdef, f"tables for non-ParamTable parameters: {sorted(bad_tables)}")
        # a kernel with NO ParamTable parameters takes tables by name, for the ones it reaches
        # through compile-time data: every one is emitted (compile()).
        for tname, table in self.tables.items():
            if not isinstance(table, ParamTable):
                self._err(self.fdef, f"tables[{tname!r}] must be a ParamTable, "
                                     f"got {type(table).__name__}")

    def _export_param(self, arg, name, ty):
        """An `export[int]` / `export[Array]` parameter: a named global the host reads/writes."""
        if ty is int:
            if name == "core":
                self._err(arg, "'core' is the compile target, not a word of RAM — annotate "
                               "it comptime[int]")
            if name in self.bindings:
                # pinned: the caller fixed the value, so it is emitted as a literal instead of
                # a RAM load — but it stays a RUNTIME value. It never decides an `if` or sizes
                # an unrolled loop, so the kernel means the same whatever the caller binds.
                v = self.bindings.pop(name)
                if isinstance(v, bool):
                    v = int(v)
                if not isinstance(v, int):
                    self._err(arg, f"binding for int parameter {name!r} must be an int, "
                                   f"got {type(v).__name__}")
                if not _INT32_MIN <= v <= _INT32_MAX:
                    self._err(arg, f"binding {name}={v} outside int32 range")
                self.pinned[name] = v
            else:
                self.uparams.append(name)
        elif ty is Array:
            if name not in self.bindings:
                self._err(arg, f"Array parameter {name!r} needs a size binding: "
                               f"compile_kernel(..., {name}=Array(n))")
            v = self.bindings.pop(name)
            if not isinstance(v, Array):
                self._err(arg, f"binding for Array parameter {name!r} must be Array(n), "
                               f"got {type(v).__name__}")
            self.arrays[name] = v.n
            if v.input:
                self.input_arrays.add(name)
            if v.host:
                self.host_arrays.add(name)
        else:
            self._err(arg, f"export[...] takes int or Array — {name!r} is a named word or array "
                           f"the host reads/writes (a compile-time object is comptime[...])")

    def _comptime_param(self, arg, name, ty):
        """A `comptime[T]` parameter. Its binding is optional here and demanded at first USE, so a
        parameter reached only from a dead `if comptime` arm needs none on that specialization."""
        if ty is Array:
            self._err(arg, f"an Array is on-core storage, not a compile-time value — annotate "
                           f"{name!r} export[Array]")
        if isinstance(ty, type) and issubclass(ty, ParamTable):
            if name in self.bindings:
                self._err(arg, f"ParamTable parameter {name!r} is bound via "
                               f"tables=dict({name}=<ParamTable>), not a binding")
            self.table_params.append(name)            # ... the program's table of that name
            self.cparams[name] = ty
            if name in self.tables:
                self.cenv[name] = self.tables[name]
            return
        if name == "core":                            # the compile target
            self.bindings.setdefault(name, self.core)
        bound = name in self.bindings
        v = self.bindings.pop(name, None)
        if ty is Group or ty is Mailbox:
            if bound and not isinstance(v, ty):
                self._err(arg, f"binding for {name!r} must be a {ty.__name__}, "
                               f"got {type(v).__name__}")
            self.xcore_params[name] = ty
            if bound:
                self.xcore[name] = v
            return
        # any other T documents the value; it is checked where it is used (only an int crosses)
        self.cparams[name] = ty
        if bound:
            self.cenv[name] = v

    def _bind_call(self, caller: "_FrontEnd", node) -> list:
        """A CALLED kernel's parameters, bound from the call `node` in `caller`.
        Returns the C arguments: a bare `int` is passed by value, a bare `Array` by reference,
        and a `comptime[T]` argument is evaluated by the host and folded into this function."""
        args, anns = self._signature()
        who = f"{self.fdef.name}()"
        if len(node.args) != len(args):
            caller._err(node, f"{who} takes {len(args)} argument(s), got {len(node.args)}")
        out = []
        for arg, actual in zip(args, node.args):
            name = arg.arg
            ann = anns.get(name)
            if isinstance(actual, ast.Starred):
                caller._err(node, "*args is not supported")
            if isinstance(ann, Export):
                caller._err(node, f"{who} has export parameters ({name!r}) — it is an entry "
                                  f"kernel, compiled with compile_kernel, and cannot be called "
                                  f"from a kernel")
            if isinstance(ann, Comptime):
                self._comptime_arg_of(caller, actual, arg, ann.ty)
            elif ann is int:
                e, ty = caller._expr(actual)
                if ty != "int":
                    caller._err(actual, f"{who}: {name!r} is an int, got a ptr")
                self.args[name] = "int"
                out.append(e)
            elif ann is Array:
                if not (isinstance(actual, ast.Name) and actual.id in caller.arrays):
                    caller._err(actual, f"{who}: {name!r} is an Array — pass one of the "
                                        f"caller's Arrays by name")
                self.arrays[name] = caller.arrays[actual.id]     # the size travels with it
                self.args[name] = "ptr"
                if actual.id in caller.plain:        # a local array: plain storage here too
                    self.args[name] = "lptr"
                    self.plain.add(name)
                out.append(ir.ArrayRef(actual.id))
            else:
                self._bad_annotation(arg, ann)
        self.param_names = set(self.args) | set(self.table_params) | set(self.xcore_params) \
            | set(self.cparams)
        return out

    def _comptime_arg_of(self, caller: "_FrontEnd", actual, arg, ty):
        """Bind the `comptime[ty]` parameter `arg` from the call argument `actual`. One of the
        caller's own comptime parameters passed straight through keeps its binding state, so a
        parameter unbound on this specialization is still only demanded where it is used."""
        name = arg.arg
        through = actual.id if isinstance(actual, ast.Name) else None
        if ty is Array:
            self._err(arg, f"an Array is on-core storage, not a compile-time value — annotate "
                           f"{name!r} as a bare Array")
        if isinstance(ty, type) and issubclass(ty, ParamTable):
            self.table_params.append(name)            # for the unbound error's wording
        if ty is Group or ty is Mailbox:
            self.xcore_params[name] = ty
        else:
            self.cparams[name] = ty
        self.origin[name] = caller.origin.get(through, through) if through else name
        if through in caller.xcore_params:
            if through not in caller.xcore:
                return
            v = caller.xcore[through]
        elif through in caller.cparams and through not in caller.cenv:
            return
        else:
            v = caller._host_eval(actual)
        if ty is Group or ty is Mailbox:
            if not isinstance(v, ty):
                caller._err(actual, f"{self.fdef.name}(): {name!r} must be a {ty.__name__}, "
                                    f"got {type(v).__name__}")
            self.xcore[name] = v
        else:
            self.cenv[name] = v

    def _unbound(self, node, name):
        """The error for using a comptime parameter this specialization did not bind."""
        table = name in self.table_params
        name = self.origin.get(name, name)            # the entry kernel's name for it
        how = f"tables=dict({name}=<ParamTable>)" if table else f"{name}=..."
        self._err(node, f"comptime parameter {name!r} has no binding on this specialization — "
                        f"pass compile_kernel(..., {how})")

    # ── the compile-time stage: python the HOST runs while compiling ──

    def _runtime_names(self) -> set:
        """Names that only exist on the core: locals, int parameters (export, or passed by a
        caller), Arrays."""
        return set(self.locals) | set(self.uparams) | set(self.pinned) | set(self.arrays) \
            | set(self.args)

    def _host_ns(self) -> dict:
        """The namespace comptime code runs in: the kernel's globals and closure, the comptime
        names, and the bound compile-time objects. Runtime names are absent, so reading one is a
        NameError (`_run_host` reports it as a stage error) rather than a silent read of some
        global."""
        ns = dict(self.fn.__globals__)
        for n, cell in zip(self.fn.__code__.co_freevars, self.fn.__closure__ or ()):
            try:
                ns[n] = cell.cell_contents
            except ValueError:                        # a cell that is not filled yet
                pass
        ns.update(self.xcore)
        ns.update(self.cenv)
        for n in self._runtime_names():
            ns.pop(n, None)
        return ns

    def _run_host(self, node, fn):
        """Run comptime code. A python exception becomes a KernelCompileError at the kernel line
        that raised it (the code is compiled with the kernel's file and line numbers)."""
        try:
            return fn()
        except KernelCompileError:
            raise
        except Exception as e:
            line, direct, tb = node.lineno, False, e.__traceback__
            while tb is not None:                     # innermost frame inside this kernel wins
                inside = (tb.tb_frame.f_code.co_filename == self.file
                          and 0 <= tb.tb_lineno - self._first_line < len(self._src_lines))
                if inside:
                    line = tb.tb_lineno
                direct = inside
                tb = tb.tb_next
            name = getattr(e, "name", None) if isinstance(e, NameError) and direct else None
            if name in self._runtime_names():
                self._err(line, f"runtime value {name!r} read in a comptime context — it only "
                                f"exists on the core (a parameter the compiler may read is "
                                f"declared comptime[...])")
            if name in self.param_names:
                self._unbound(line, name)
            self._err(line, f"comptime code raised {type(e).__name__}: {e}")

    def _is_comptime(self, node) -> bool:
        """`node` is the name `comptime` (resolved, so an alias works and a look-alike does not)."""
        return isinstance(node, ast.Name) and self._lookup_closure(node.id)[1] is comptime

    def _is_comptime_call(self, node) -> bool:
        return isinstance(node, ast.Call) and self._is_comptime(node.func)

    def _host_eval(self, node):
        """Evaluate one expression on the host, with python semantics."""
        code = compile(ast.Expression(body=node), self.file, "eval")
        ns = self._host_ns()
        return self._run_host(node, lambda: eval(code, ns))

    def _comptime_arg(self, call):
        """The value of a `comptime(expr)` call."""
        if call.keywords or len(call.args) != 1 or isinstance(call.args[0], ast.Starred):
            self._err(call, "comptime(...) takes exactly one expression")
        return self._host_eval(call.args[0])

    def _static(self, node) -> tuple[bool, object]:
        """(True, value) if `node` is a compile-time value by its SPELLING: a `comptime(...)` call,
        or a name / attribute / subscript chain rooted at a comptime name (a comptime local or
        parameter, or a closure name). Reading a field of compile-time data is compile-time and
        needs no marker — the data does not exist on the core; computing with it does need one."""
        if self._is_comptime_call(node):
            return True, self._comptime_arg(node)
        root = node
        while isinstance(root, (ast.Attribute, ast.Subscript)):
            root = root.value
        if not isinstance(root, ast.Name) or root.id in self._runtime_names():
            return False, None
        if root.id in self.cparams and root.id not in self.cenv:
            self._unbound(node, root.id)
        if root.id in self.cenv or (root.id not in self.param_names
                                    and self._lookup_closure(root.id)[0]):
            return True, self._host_eval(node)
        return False, None

    def _cross(self, node, v, what="comptime value", arg=False):
        """A comptime value entering runtime code: an int32 crosses as a literal, an `OnCore`
        object as what it says it is there. `arg`: as a call argument, which may be several."""
        if isinstance(v, OnCore):
            e = v.lower(self, node)
            if isinstance(e, tuple) and not arg:
                self._err(node, f"{what} is several C arguments — it is only valid as a call "
                                f"argument (init_pulse_params(gate.pulses))")
            return e
        try:
            v = operator.index(v)                     # int, bool, numpy integers
        except TypeError:
            if isinstance(v, ParamTable):
                self._err(node, f"{what} is a {type(v).__name__} — on the core it is its "
                                f"channel (.ch), a slot ([\"x90\"]), its carrier (.freq) or "
                                f"the whole table as a call argument (.pulses)")
            self._err(node, f"{what} is a {type(v).__name__} — only an int crosses into runtime "
                            f"code (convert it on the host: round(), units.*_to_code, ...)")
        if not _INT32_MIN <= v <= _INT32_MAX:
            self._err(node, f"{what} = {v} outside int32 range")
        return ir.Const(v)

    def _bind_comptime(self, node, name, value):
        """Define a comptime name. A name has ONE stage: it is the compiler's or the core's."""
        if name in self.param_names:
            self._err(node, f"assignment to kernel parameter {name!r}")
        if name in self._runtime_names():
            self._err(node, f"{name!r} is a runtime local — a name is compile-time or runtime, "
                            f"never both")
        self.cenv[name] = value

    def _comptime_block(self, node):
        """`with comptime:` — the host runs the body as plain python (floats, lists, numpy, any
        call); the names it assigns become comptime names. Nothing is emitted."""
        ns = self._host_ns()
        before = dict(ns)
        code = compile(ast.Module(body=node.body, type_ignores=[]), self.file, "exec")
        self._run_host(node, lambda: exec(code, ns))
        for name, value in ns.items():
            if name != "__builtins__" and not (name in before and before[name] is value):
                self._bind_comptime(node, name, value)
        return []

    def _unroll(self, node):
        """`for <targets> in comptime(<iterable>):` — the host iterates; the body is compiled once
        per item, with the targets bound as comptime names (any python object)."""
        names = []
        for t in ast.walk(node.target):
            if isinstance(t, ast.Name):
                names.append(t.id)
            elif not isinstance(t, (ast.Tuple, ast.List, ast.Starred, ast.expr_context)):
                self._err(node, "the for target must be a name or a tuple of names")
        items = self._run_host(node, lambda: list(self._comptime_arg(node.iter)))
        # the host does the unpacking, so `for i, (a, b) in comptime(...)` means what python says
        bind = ast.Module(body=[ast.Assign(targets=[node.target],
                                           value=ast.Name(id="__rq_item", ctx=ast.Load()))],
                          type_ignores=[])
        ast.copy_location(bind.body[0], node)
        code = compile(ast.fix_missing_locations(bind), self.file, "exec")
        out = []
        self._loops.append("unrolled")
        for item in items:
            if self._ret is not None:
                break
            ns = {"__rq_item": item}
            self._run_host(node, lambda: exec(code, ns))
            for name in names:
                self._bind_comptime(node, name, ns[name])
            out.extend(self._block(node.body))
        self._loops.pop()
        return out

    # ── the program's ParamTables ──

    def _live(self, node, table: ParamTable) -> _RTable:
        """`table` placed in this program — what its handles lower through. It must be one of
        compile_kernel's tables=, found by identity."""
        for name, t in self.tables.items():
            if t is table:
                return self._resolve_named(node, name)
        self._err(node, "this ParamTable is not one of the program's tables — pass it in "
                        "compile_kernel(tables=...)")

    def _resolve_named(self, node, tname) -> _RTable:
        """Place the program's table `tname` on first reference: assign slots (dict order),
        allocate every pulse's envelope, compute the per-slot codes, and find its channel. Dead
        branches never reach here (they were eliminated before)."""
        if tname in self._resolved:
            return self._resolved[tname]
        table = self.tables[tname]
        if table.core is not None and table.core != self.core:
            raise ValueError(f"ParamTable {tname!r} was resolved on core {table.core}, but this "
                             f"kernel is compiled for core {self.core}")
        try:
            chinfo = self.m.channel(table.channel, self.core)  # ValueError on unknown index
        except ValueError as e:
            raise ValueError(f"ParamTable {tname!r}: {e}") from None
        prev = self._channel_used.get(table.channel)
        if prev is not None:
            raise ValueError(f"ParamTable {tname!r} and {prev!r} both bind channel "
                             f"{table.channel} — one table per channel")
        if len(table.pulses) > chinfo.slot_count:
            self._err(node, f"ParamTable {tname!r} has {len(table.pulses)} pulses but channel "
                            f"{table.channel} ({chinfo.cname}) has only {chinfo.slot_count} "
                            f"slot(s)")
        self._channel_used[table.channel] = tname
        if isinstance(table, DioTable):
            if chinfo.kind != "dio":
                self._err(node, f"DioTable {tname!r} bound to channel {table.channel} "
                                f"({chinfo.name}), which is a {chinfo.kind} channel, not dio")
            slot_codes = [(mask, value, 0, dur) for mask, value, dur in table.pulses.values()]
            rt = _RTable(name=tname, table=table, cname=chinfo.cname, base=chinfo.base,
                         count=len(table.pulses), carrier_code=0, slot_codes=slot_codes)
            self._resolved[tname] = rt
            return rt
        if chinfo.kind == "dio":
            self._err(node, f"ParamTable {tname!r} bound to dio channel {chinfo.name}: use a DioTable")
        alloc = self.allocs.setdefault(chinfo.index, EnvelopeAllocator(chinfo.env_depth))
        slot_codes = []
        for pname, pulse in table.pulses.items():
            lines = pulse.packed_lines(self.m, chinfo.index, self.core)
            line0 = alloc.add(lines, name=f"{tname}[{pname!r}]")
            slot_codes.append((pulse.phase_code(), pulse.amp_code(), line0, len(lines)))
        rt = _RTable(name=tname, table=table, cname=chinfo.cname, base=chinfo.base,
                     count=len(table.pulses), carrier_code=table.freq_code(self.m),
                     slot_codes=slot_codes)
        self._resolved[tname] = rt
        return rt

    # ── statements ──

    def _block(self, stmts, drop_docstring=False):
        out = []
        for i, s in enumerate(stmts):
            if self._ret is not None:     # a taken `return`: what follows is never compiled
                break
            if (drop_docstring and i == 0 and isinstance(s, ast.Expr)
                    and isinstance(s.value, ast.Constant) and isinstance(s.value.value, str)):
                continue
            out.extend(self._stmt(s))
        return out

    def _stmt(self, node):
        if isinstance(node, ast.Assign):
            return self._assign(node)
        if isinstance(node, ast.AugAssign):
            return self._aug_assign(node)
        if isinstance(node, ast.Expr):
            if self._is_comptime_call(node.value):
                self._err(node, "a bare comptime(...) statement does nothing — host statements "
                                "go in a `with comptime:` block")
            if isinstance(node.value, ast.Call):
                call = self._call(node.value)     # a kernel that compiled to nothing is nothing
                return [ir.CallStmt(call, node.lineno)] if isinstance(call, ir.Call) else []
            self._err(node, "an expression statement must be a call")
        if isinstance(node, ast.With):
            item = node.items[0]
            if (len(node.items) != 1 or item.optional_vars
                    or not self._is_comptime(item.context_expr)):
                self._err(node, "the only `with` in a kernel is `with comptime:`")
            return self._comptime_block(node)
        if isinstance(node, ast.If):
            return self._if(node)
        if isinstance(node, ast.While):
            return self._while(node)
        if isinstance(node, ast.For):
            return self._for(node)
        if isinstance(node, (ast.Break, ast.Continue)):
            if self._loops and self._loops[-1] == "unrolled":
                self._err(node, "break/continue inside a `for ... in comptime(...)` body is not "
                                "supported — the body is emitted once per item, so there is no "
                                "loop on the core to leave")
            return [ir.Break(node.lineno) if isinstance(node, ast.Break)
                    else ir.Continue(node.lineno)]
        if isinstance(node, ast.Pass):
            return []
        if isinstance(node, ast.Return):
            if self.parent is None:
                self._err(node, "the entry kernel returns nothing — its results go through "
                                "export[Array] parameters")
            if self._runtime:
                self._err(node, "a `return` under a branch or loop on the core is not supported "
                                "— a kernel returns where the COMPILER can tell it ends: its "
                                "last statement, or the live arm of an `if comptime`")
            value = None
            if node.value is not None:
                value, ty = self._expr(node.value)
                if ty != "int":
                    self._err(node, "a kernel returns an int")
            self._ret = (value, node.lineno)
            return []
        self._err(node, f"unsupported statement: {type(node).__name__}")

    def _assign(self, node):
        if len(node.targets) != 1:
            self._err(node, "chained assignment (a = b = ...) is not supported")
        tgt = node.targets[0]
        if isinstance(tgt, ast.Name):
            v = node.value
            if (isinstance(v, ast.BinOp) and isinstance(v.op, ast.Mult)
                    and isinstance(v.left, ast.List)):
                return self._local_array(node, tgt.id, v)
            return [self._assign_name(node, tgt.id, v)]
        if isinstance(tgt, ast.Subscript):
            self._no_comptime_store(node, tgt)
            target = self._subscript(tgt)
            value, ty = self._expr(node.value)
            if ty != "int":
                self._err(node, "a ptr where an int is expected: array/pointer elements "
                                "hold int32")
            return [ir.Assign(target, value, node.lineno)]
        if isinstance(tgt, ast.Tuple):
            self._err(node, "tuple assignment is not supported")
        self._err(node, f"unsupported assignment target: {type(tgt).__name__}")

    def _local_array(self, node, name, value):
        """`f = [0] * comptime(n)` — a local array of n int32. It is plain storage
        of this function, not a host-visible Array: with constant indices the C compiler keeps
        its elements in registers. The statement (re)fills it, so it may sit in a loop."""
        if name in self.param_names:
            self._err(node, f"assignment to kernel parameter {name!r}")
        self._not_comptime(node, name)
        if name in self.locals:
            self._err(node, f"{name!r} is a {self.locals[name]} but is assigned an array")
        how = "a local array is created as `name = [<int constant>] * <compile-time size>`"
        if len(value.left.elts) != 1:
            self._err(node, how)
        fill, _ = self._expr(value.left.elts[0])
        size, _ = self._expr(value.right)
        if not isinstance(fill, ir.Const):
            self._err(node, how)
        if not isinstance(size, ir.Const):
            self._err(node, "the size of a local array is a compile-time int — "
                            "`[0] * comptime(n)`")
        if size.value < 1:
            self._err(node, f"a local array needs at least one element, got {size.value}")
        if self.local_arrays.setdefault(name, size.value) != size.value:
            self._err(node, f"{name!r} is an array of {self.local_arrays[name]} elements, "
                            f"re-created with {size.value}")
        self.arrays[name] = size.value
        self.plain.add(name)
        return [ir.Assign(ir.Index(ir.ArrayRef(name), ir.Const(i)), fill, node.lineno)
                for i in range(size.value)]

    def _assign_name(self, node, name, value_node):
        if name in self.param_names:
            self._err(node, f"assignment to kernel parameter {name!r} — copy it to a local "
                            f"first")
        if name in self.arrays:
            self._err(node, f"{name!r} is an array — assign its elements ({name}[i] = ...)")
        self._not_comptime(node, name)
        # p = ptr(buf[, k]) is type syntax, not a call
        if (isinstance(value_node, ast.Call) and isinstance(value_node.func, ast.Name)
                and value_node.func.id == "ptr"):
            value, ty = self._ptr_of(value_node), "ptr"
        else:
            value, ty = self._expr(value_node)
        old = self.locals.get(name)
        if old is not None and old != ty:
            self._err(node, f"{name!r} is a {old} but is assigned a {ty}")
        self.locals[name] = ty
        return ir.Assign(ir.Var(name, ty), value, node.lineno)

    def _no_comptime_store(self, node, target):
        """`gate["x90"] = ...`: compile-time data is not on the core, so nothing stores into it."""
        root = target.value
        if isinstance(root, ast.Name) and (root.id in self.cenv or root.id in self.cparams):
            self._err(node, f"cannot assign into {root.id!r} — it is compile-time data, not "
                            f"storage on the core (a ParamTable is retuned by the host)")

    def _not_comptime(self, node, name):
        if name in self.cenv:
            self._err(node, f"{name!r} is a comptime name — it is only assigned inside a "
                            f"`with comptime:` block (a name is compile-time or runtime, never "
                            f"both)")

    def _ptr_of(self, call):
        if call.keywords:
            self._err(call, "keyword arguments are not supported")
        if not 1 <= len(call.args) <= 2:
            self._err(call, "ptr() takes ptr(buf) or ptr(buf, k)")
        base = call.args[0]
        if not (isinstance(base, ast.Name) and base.id in self.arrays):
            self._err(call, "ptr() of a non-Array — pointers only point into Array "
                            "parameters")
        if base.id in self.plain:
            self._err(call, f"ptr() of the local array {base.id!r} is not supported — index it")
        offset = None
        if len(call.args) == 2:
            offset, ty = self._expr(call.args[1])
            if ty != "int":
                self._err(call, "ptr() offset must be an int")
        return ir.PtrOf(base.id, offset)

    def _aug_assign(self, node):
        op = _BINOPS.get(type(node.op))
        if op is None:
            if isinstance(node.op, ast.Div):
                self._err(node, "'/' is float division — use '//'")
            self._err(node, f"unsupported operator: {type(node.op).__name__}")
        value, vty = self._expr(node.value)
        if isinstance(node.target, ast.Name):
            name = node.target.id
            if name in self.param_names:
                self._err(node, f"assignment to kernel parameter {name!r} — copy it to a "
                                f"local first")
            self._not_comptime(node, name)
            if name not in self.locals:
                self._err(node, f"unknown name {name!r}")
            lty = self.locals[name]
            combined, _ = self._binop(node, op, ir.Var(name, lty), lty, value, vty)
            return [ir.Assign(ir.Var(name, lty), combined, node.lineno)]
        if isinstance(node.target, ast.Subscript):
            self._no_comptime_store(node, node.target)
            load = self._subscript(node.target)
            store = self._subscript(node.target)
            combined, _ = self._binop(node, op, load, "int", value, vty)
            return [ir.Assign(store, combined, node.lineno)]
        self._err(node, f"unsupported assignment target: {type(node.target).__name__}")

    def _if(self, node):
        if self._is_comptime_call(node.test):
            # `if comptime(...)`: the compiler decides. The dead arm is never looked at, so it may
            # reference tables (or anything else) unbound on this specialization.
            value = self._comptime_arg(node.test)
            live = self._run_host(node, lambda: bool(value))
            return self._block(node.body if live else node.orelse)
        cond, ty = self._expr(node.test)
        if ty != "int":
            self._err(node, "an if condition must be an int")
        if isinstance(cond, ir.Const):
            # the marker is mandatory, so that its ABSENCE is informative too: a bare `if` is
            # always a branch on the core
            self._err(node, "this condition is known at compile time — write `if comptime(...)` "
                            "(a bare `if` is always a branch on the core)")
        self._runtime += 1
        then, orelse = self._block(node.body), self._block(node.orelse)
        self._runtime -= 1
        return [ir.If(cond, then, orelse, node.lineno)]

    def _loop_body(self, stmts):
        self._loops.append("core")
        self._runtime += 1
        body = self._block(stmts)
        self._runtime -= 1
        self._loops.pop()
        return body

    def _while(self, node):
        if node.orelse:
            self._err(node, "while-else is not supported")
        cond, ty = self._expr(node.test)
        if ty != "int":
            self._err(node, "a while condition must be an int")
        return [ir.While(cond, self._loop_body(node.body), node.lineno)]

    def _for(self, node):
        if node.orelse:
            self._err(node, "for-else is not supported")
        if self._is_comptime_call(node.iter):
            return self._unroll(node)
        if not isinstance(node.target, ast.Name):
            self._err(node, "the for target must be a plain name")
        it = node.iter
        if not (isinstance(it, ast.Call) and isinstance(it.func, ast.Name)
                and it.func.id == "range"):
            self._err(node, "for only iterates range(stop | start, stop[, step]) — a loop on "
                            "the core — or comptime(<iterable>), which the compiler unrolls")
        if it.keywords:
            self._err(node, "keyword arguments are not supported")
        if not 1 <= len(it.args) <= 3:
            self._err(node, f"range() takes 1-3 arguments, got {len(it.args)}")
        exprs = []
        for a in it.args:
            e, ty = self._expr(a)
            if ty != "int":
                self._err(node, "range() bounds must be ints")
            exprs.append(e)
        if len(exprs) == 1:
            start, stop, step = ir.Const(0), exprs[0], ir.Const(1)
        elif len(exprs) == 2:
            start, stop, step = exprs[0], exprs[1], ir.Const(1)
        else:
            start, stop, step = exprs
        if isinstance(step, ir.Const) and step.value == 0:
            self._err(node, "range() step must not be zero")
        name = node.target.id
        if name in self.param_names:
            self._err(node, f"assignment to kernel parameter {name!r} — the for target "
                            f"must be a local")
        self._not_comptime(node, name)
        old = self.locals.get(name)
        if old is not None and old != "int":
            self._err(node, f"{name!r} is a {old} but is used as a for counter")
        self.locals[name] = "int"
        return [ir.For(ir.Var(name, "int"), start, stop, step, self._loop_body(node.body),
                       node.lineno)]

    # ── expressions: every path returns (ir_node, "int" | "ptr") ──

    def _expr(self, node):
        if isinstance(node, ast.Constant):
            return self._constant(node)
        if isinstance(node, ast.Name):
            return self._name(node)
        if isinstance(node, ast.BinOp):
            op = _BINOPS.get(type(node.op))
            if op is None:
                if isinstance(node.op, ast.Div):
                    self._err(node, "'/' is float division — use '//'")
                self._err(node, f"unsupported operator: {type(node.op).__name__}")
            lhs, lt = self._expr(node.left)
            rhs, rt = self._expr(node.right)
            return self._binop(node, op, lhs, lt, rhs, rt)
        if isinstance(node, ast.Compare):
            if len(node.ops) != 1:
                self._err(node, "chained comparisons are not supported — split with 'and'")
            op = _CMPOPS.get(type(node.ops[0]))
            if op is None:
                self._err(node, f"unsupported comparison: {type(node.ops[0]).__name__}")
            lhs, lt = self._expr(node.left)
            rhs, rt = self._expr(node.comparators[0])
            return self._binop(node, op, lhs, lt, rhs, rt)
        if isinstance(node, ast.BoolOp):
            return self._boolop(node)
        if isinstance(node, ast.UnaryOp):
            return self._unary(node)
        if isinstance(node, (ast.Subscript, ast.Attribute)) or self._is_comptime_call(node):
            # comptime(expr), or a field / element of compile-time data (codes[i], op.slot)
            static, value = self._static(node)
            if static:
                return self._cross(node, value), "int"
        if isinstance(node, ast.Subscript):
            return self._subscript(node), "int"
        if isinstance(node, ast.Call):
            return self._call(node, value=True), "int"
        if isinstance(node, ast.Attribute):
            self._err(node, "attribute access is on compile-time data only (a comptime name or "
                            "a closure value — gate.ch, op.slot)")
        self._err(node, f"unsupported expression: {type(node).__name__}")

    def _constant(self, node):
        v = node.value
        if isinstance(v, bool):
            v = int(v)
        if isinstance(v, int):
            if not _INT32_MIN <= v <= _INT32_MAX:
                self._err(node, f"constant {v} outside int32 range")
            return ir.Const(v), "int"
        if isinstance(v, float):
            self._err(node, f"float literal {v!r} — kernels are int32-only (convert on the "
                            f"host with riscq.pulses.units)")
        self._err(node, f"unsupported literal: {v!r}")

    def _name(self, node):
        n = node.id
        if n in self.locals:
            return ir.Var(n, self.locals[n]), self.locals[n]
        if self.args.get(n) == "int":
            return ir.Var(n, "int"), "int"
        if n in self.cenv:
            return self._cross(node, self.cenv[n], f"comptime {n!r}"), "int"
        if n in self.cparams:
            self._unbound(node, n)
        if n in self.pinned:
            return ir.Param(n, self.pinned[n]), "int"
        if n in self.uparams:
            return ir.Param(n), "int"
        if n in self.arrays:
            self._err(node, f"Array {n!r} can only be indexed, passed to a call, or given "
                            f"to ptr()")
        if n in self.xcore_params:
            self._err(node, f"{self.xcore_params[n].__name__} {n!r} is only a call argument "
                            f"(publish/remote/barrier/signal/wait_signal)")
        found, v = self._lookup_closure(n)
        if found:
            if isinstance(v, bool):
                v = int(v)
            if not isinstance(v, int):
                self._err(node, f"{n!r} does not fold to an int constant "
                                f"(it is a {type(v).__name__})")
            if not _INT32_MIN <= v <= _INT32_MAX:
                self._err(node, f"constant {n} = {v} outside int32 range")
            return ir.Const(v), "int"
        self._err(node, f"unknown name {n!r}")

    def _lookup_closure(self, name):
        code = self.fn.__code__
        if self.fn.__closure__ and name in code.co_freevars:
            return True, self.fn.__closure__[code.co_freevars.index(name)].cell_contents
        if name in self.fn.__globals__:
            return True, self.fn.__globals__[name]
        return False, None

    def _binop(self, node, op, lhs, lt, rhs, rt):
        if lt == "int" and rt == "int":
            if isinstance(lhs, ir.Const) and isinstance(rhs, ir.Const):
                return ir.Const(self._fold_binop(node, op, lhs.value, rhs.value)), "int"
            return ir.BinOp(op, lhs, rhs), "int"
        if op in ("+", "-") and lt == "ptr" and rt == "int":
            return ir.BinOp(op, lhs, rhs), "ptr"
        if op in _CMP_STRS and lt == "ptr" and rt == "ptr":
            return ir.BinOp(op, lhs, rhs), "int"
        self._err(node, f"a ptr where an int is expected: pointers support only p ± int and "
                        f"pointer-pointer comparison (got {lt} {op} {rt})")

    def _fold_binop(self, node, op, a, b):
        """Compile-time arithmetic with the RUNTIME's semantics: int32 wrap (-fwrapv) and C
        truncation-toward-zero for // and %."""
        if op == "+":
            r = a + b
        elif op == "-":
            r = a - b
        elif op == "*":
            r = a * b
        elif op in ("//", "%"):
            if b == 0:
                self._err(node, "division by zero in a constant expression")
            q = abs(a) // abs(b)
            if (a < 0) != (b < 0):
                q = -q
            r = q if op == "//" else a - q * b
        elif op in ("<<", ">>"):
            if not 0 <= b < 32:
                self._err(node, f"constant shift by {b} (must be 0..31)")
            r = a << b if op == "<<" else a >> b
        elif op == "&":
            r = a & b
        elif op == "|":
            r = a | b
        elif op == "^":
            r = a ^ b
        elif op in _CMP_STRS:
            r = int({"<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b,
                     "==": a == b, "!=": a != b}[op])
        else:
            raise AssertionError(op)
        return _wrap32(r)

    def _boolop(self, node):
        op = "and" if isinstance(node.op, ast.And) else "or"
        parts = []
        for v in node.values:
            e, ty = self._expr(v)
            if ty != "int":
                self._err(node, f"'{op}' operands must be int (comparisons yield 0/1), "
                                f"got ptr")
            parts.append(e)
        if all(isinstance(p, ir.Const) for p in parts):
            if op == "and":
                return ir.Const(int(all(p.value != 0 for p in parts))), "int"
            return ir.Const(int(any(p.value != 0 for p in parts))), "int"
        out = parts[0]
        for p in parts[1:]:
            out = ir.BinOp(op, out, p)
        return out, "int"

    def _unary(self, node):
        e, ty = self._expr(node.operand)
        if isinstance(node.op, ast.Not):
            if ty != "int":
                self._err(node, "'not' needs an int operand")
            if isinstance(e, ir.Const):
                return ir.Const(int(e.value == 0)), "int"
            return ir.Not(e), "int"
        if isinstance(node.op, ast.USub):
            if isinstance(e, ir.Const):
                v = -e.value
                if not _INT32_MIN <= v <= _INT32_MAX:
                    self._err(node, f"constant {v} outside int32 range")
                return ir.Const(v), "int"
            self._err(node, "unary '-' only applies to constants — write 0 - x")
        if isinstance(node.op, ast.UAdd):
            if isinstance(e, ir.Const):
                return e, "int"
            self._err(node, "unary '+' only applies to constants")
        if isinstance(node.op, ast.Invert):
            if ty != "int":
                self._err(node, "'~' needs an int operand")
            return (ir.Const(~e.value) if isinstance(e, ir.Const) else ir.Inv(e)), "int"
        self._err(node, f"unsupported operator: {type(node.op).__name__}")

    def _subscript(self, node):
        """buf[i] / p[k] (load or store target)."""
        if isinstance(node.slice, (ast.Slice, ast.Tuple)):
            self._err(node, "slicing / multi-dim indexing is not supported — index elements")
        base = node.value
        idx, ity = self._expr(node.slice)
        if ity != "int":
            self._err(node, "an index must be an int")
        if isinstance(base, ast.Name):
            n = base.id
            if n in self.arrays:
                if isinstance(idx, ir.Const) and not 0 <= idx.value < self.arrays[n]:
                    self._err(node, f"constant index {idx.value} outside array {n!r} "
                                    f"[0, {self.arrays[n]})")
                return ir.Index(ir.ArrayRef(n), idx)
            if self.locals.get(n) == "ptr":
                return ir.Index(ir.Var(n, "ptr"), idx)
        self._expr(base)  # raises for unknown names / unsupported bases
        self._err(node, "subscripting a plain int — only Arrays and ptr locals can be "
                        "indexed")

    # ── the cross-core ops: every constant folds from the binding ──

    def _xcore_call(self, node, name):
        args = node.args
        if not args or not (isinstance(args[0], ast.Name) and args[0].id in self.xcore_params):
            self._err(node, f"{name}() takes a Group/Mailbox parameter first")
        if args[0].id not in self.xcore:
            self._unbound(node, args[0].id)
        obj = self.xcore[args[0].id]
        want = {"publish": (Group, 2), "remote": (Group, 2), "barrier": (Group, 1),
                "signal": (Mailbox, 2), "wait_signal": (Mailbox, 1)}[name]
        if not isinstance(obj, want[0]) or len(args) != want[1]:
            self._err(node, f"{name}() takes ({want[0].__name__}{', x' if want[1] == 2 else ''})")
        if isinstance(obj, Group):
            if name == "barrier":
                return ir.Call("barrier", [ir.Const(obj.id), ir.Const(len(obj.members))])
            if name == "publish":
                if self.core not in obj.members:
                    self._err(node, f"core {self.core} is not a member of group {args[0].id!r} "
                                    f"{obj.members} — it cannot publish to it")
                bit, _ = self._expr(args[1])
                return ir.Call("publish", [ir.Const(obj.id), ir.Const(obj.slot_of(self.core)), bit])
            # remote(g, q): q must fold to a member's core index
            q, _ = self._expr(args[1])
            if not isinstance(q, ir.Const) or q.value not in obj.members:
                self._err(node, f"remote({args[0].id}, q): q must be a constant member of "
                                f"{obj.members}")
            return ir.Call("remote", [ir.Const(obj.id), ir.Const(obj.slot_of(q.value))])
        if name == "signal":
            if self.core != obj.sender:
                self._err(node, f"only core {obj.sender} (the sender) may signal {args[0].id!r}; "
                                f"this is core {self.core}")
            x, _ = self._expr(args[1])
            node = self.m.inbox_node(obj.receiver, obj.receiver_board)
            return ir.Call("signal", [ir.Const(node, f"RQ_INBOX_NODE({obj.receiver_board}, {obj.receiver})"),
                                      ir.Const(obj.index), x])
        if self.core != obj.receiver:
            self._err(node, f"only core {obj.receiver} (the receiver) may wait on {args[0].id!r}; "
                            f"this is core {self.core}")
        return ir.Call("wait_signal", [ir.Const(obj.index)])

    def _arg(self, node):
        """A C call's argument: an expression — or a compile-time object that is several
        arguments there (`gate.pulses`)."""
        if isinstance(node, (ast.Subscript, ast.Attribute)) or self._is_comptime_call(node):
            static, v = self._static(node)
            if static:
                return self._cross(node, v, arg=True)
        elif isinstance(node, ast.Name) and isinstance(self.cenv.get(node.id), OnCore):
            return self._cross(node, self.cenv[node.id], f"comptime {node.id!r}", arg=True)
        return self._expr(node)[0]

    def _kernel_call(self, node, k: Kernel, value: bool) -> ir.Call:
        """A call to another @kernel. The callee is compiled as its own C function
        for THIS call — its compile-time arguments folded in — and always inlined, so a recursion
        over compile-time data (a tree of ops) simply unfolds; one that no `if comptime` ends
        hits the depth limit."""
        if self.depth >= _MAX_CALL_DEPTH:
            self._err(node, f"kernel calls nest deeper than {_MAX_CALL_DEPTH} — a call is "
                            f"expanded while compiling, so a recursion must be ended by an "
                            f"`if comptime(...)`")
        callee = _FrontEnd(k, self.m, self.tables, {}, self.core, parent=self)
        args = callee._bind_call(self, node)
        try:
            fn = callee.compile_function()
        except KernelCompileError as e:
            raise KernelCompileError(f"{e}\n  called from {self.file}:{node.lineno}") from None
        if value and fn.ret is None:
            self._err(node, f"{k.__name__}() returns nothing — it cannot be used as a value")
        if (not fn.body and (fn.ret is None or isinstance(fn.ret, ir.Const))
                and all(_pure(a) for a in args)):
            return fn.ret                 # it compiled to nothing, or to a constant: so is the call
        return ir.Call(self._emit(fn).name, args)

    def _call(self, node, value=False):
        """A call by name: a cross-core op, another @kernel, or a C op from riscq.h / a user
        header. `value`: the result is used (a kernel that returns nothing is then an error).
        Returns the ir.Call — or, for a kernel that compiled to a constant / to nothing, that
        Const / None."""
        if not isinstance(node.func, ast.Name):
            self._err(node, "calls are by plain name only (f(a, b))")
        if node.keywords:
            self._err(node, "keyword arguments are not supported — calls are positional")
        name = node.func.id
        if name in _XCORE_OPS:
            return self._xcore_call(node, name)
        if name == "ptr":
            self._err(node, "ptr() can only appear as `p = ptr(buf)` or `p = ptr(buf, k)`")
        if name == "range":
            self._err(node, "range() can only be the iterator of a for loop")
        found, obj = self._lookup_closure(name)
        if found and isinstance(obj, Kernel):
            return self._kernel_call(node, obj, value)
        args = []
        for a in node.args:
            if isinstance(a, ast.Starred):
                self._err(node, "*args is not supported")
            # an Array decays to a pointer
            if isinstance(a, ast.Name) and a.id in self.arrays:
                args.append(ir.ArrayRef(a.id))
                continue
            e = self._arg(a)        # int and ptr both pass by value
            args.extend(e) if isinstance(e, tuple) else args.append(e)
        return ir.Call(name, args)
