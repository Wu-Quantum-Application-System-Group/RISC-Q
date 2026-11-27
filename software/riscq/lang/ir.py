"""The kernel-language IR: flat typed dataclasses, no behavior.

kernel.py produces it (validated, constants folded, dead branches eliminated, ParamTables
resolved to pulse-table slots + envelope addresses); backend_c.py consumes it. It is the stable
midpoint for tests and the seam for any future second backend. Statements carry the kernel's
python source line so the backend can emit #line directives.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# ── expressions ──


@dataclass
class Const:
    """A folded int32 constant. cname carries a symbolic C name (a channel macro RF_CHi — riscq.h
    #defines it to the same value via riscq_map.h) purely for readable output."""

    value: int
    cname: str | None = None


@dataclass
class Var:
    """A local variable; ty is "int" (int32_t) or "ptr" (volatile int32_t *)."""

    name: str
    ty: str


@dataclass
class Param:
    """An `export[int]` kernel parameter: a volatile int32 global read — or, when the caller
    pinned it (`value` set), that literal. A pinned parameter is still a RUNTIME value: the front
    end never folds it, so the kernel's branches and loops do not depend on what a caller binds."""

    name: str
    value: int | None = None


@dataclass
class ArrayRef:
    """An Array parameter, as an Index base or a call argument (C pointer decay) — the global
    of an entry kernel's `export[Array]`, or a called kernel's pointer parameter."""

    name: str


@dataclass
class TableRef:
    """A live ParamTable's .data struct, as a call argument (table.pulses decay): emits the
    bare symbol name — C decays the array to a `struct rq_slot *`."""

    name: str


@dataclass
class BinOp:
    """op in  + - * // % << >> & | ^  < <= > >= == !=  and or.
    // and % emit as C / and % (truncation toward zero — the documented deviation from
    python for negative operands); and/or emit as && / || (short-circuit, 0/1 result)."""

    op: str
    lhs: object
    rhs: object


@dataclass
class Not:
    """`not x` — C `!x`, yields 0/1."""

    operand: object


@dataclass
class Inv:
    """`~x` — bitwise NOT."""

    operand: object


@dataclass
class Index:
    """buf[i] / p[k] — an element load, or the target of an element store."""

    base: object  # ArrayRef | Var(ty="ptr")
    index: object


@dataclass
class PtrOf:
    """ptr(buf) / ptr(buf, k) — only ever the RHS of an assignment to a ptr local."""

    array: str
    offset: object | None = None


@dataclass
class Call:
    """A by-name call — a riscq.h / user-header op, or a called kernel's `Function`. ParamTable
    arguments are already folded (channel base Const, slot-index Const, or the table.pulses
    (base, TableRef, count) triple), Array arguments to ArrayRefs; everything else is an
    int32/ptr expression."""

    name: str
    args: list


# ── statements (line = the kernel's python source line) ──


@dataclass
class Assign:
    target: object  # Var | Index
    value: object
    line: int


@dataclass
class For:
    """for var in range(start, stop, step) — emitted as a C for-loop."""

    var: Var
    start: object
    stop: object
    step: object
    body: list
    line: int


@dataclass
class While:
    cond: object
    body: list
    line: int


@dataclass
class If:
    """A RUNTIME if — an `if comptime(...)` was resolved by the front end."""

    cond: object
    then: list
    orelse: list
    line: int


@dataclass
class Break:
    line: int


@dataclass
class Continue:
    line: int


@dataclass
class CallStmt:
    call: Call
    line: int


# ── per-kernel container ──


@dataclass
class Table:
    """One live ParamTable: the backend materializes it as a host-retunable .data
    `volatile struct rq_slot name[count]`; riscq.run fills the struct from `slot_codes`. cname is
    the channel macro (RF_CHi) and carrier_code the folded `table.freq` — carried for the runner /
    tests (the body already holds them as folded Consts, so the backend needs only name+count)."""

    name: str
    cname: str
    count: int
    carrier_code: int
    slot_codes: list  # [(phase, amp, env, dur), ...] in slot order


@dataclass
class Function:
    """A @kernel called from a kernel, compiled for ONE call: its compile-time
    arguments are already folded into `body`, so only the runtime ones are left as parameters —
    `(name, "int")` passed by value, `(name, "ptr")` an Array passed by reference (`"lptr"` when
    it is a caller's LOCAL array: plain, not volatile, storage). The backend
    emits it as an always-inlined C function ahead of its caller."""

    name: str  # the C name: <kernel>__<n>, unique in the program
    kernel: str  # the python name, for the comment
    src_file: str
    def_line: int
    params: list  # [(name, "int" | "ptr" | "lptr"), ...] in signature order; lptr = a local array
    locals: dict[str, str]
    body: list
    ret: object | None = None  # the returned int expression; None = void
    ret_line: int = 0
    local_arrays: dict = field(default_factory=dict)  # local array -> element count


@dataclass
class KernelIR:
    name: str
    src_file: str
    def_line: int
    params: list[str]  # unbound int params, signature order
    arrays: dict[str, int]  # Array name -> element count
    input_arrays: set[str]  # Array names that are host-preloaded inputs (.data, not .bss)
    host_arrays: dict  # Array name -> (byte offset in the core's host window, element count)
    locals: dict[str, str]  # local name -> "int" | "ptr"
    tables: list[Table]  # live ParamTables, resolution order
    body: list
    includes: list[str] = field(default_factory=list)
    functions: list = field(default_factory=list)  # the called kernels, callee before caller
    local_arrays: dict = field(default_factory=dict)  # main's local arrays -> element count
