"""riscq.lang — the @kernel language: a typed python subset compiled to C."""

from riscq.lang.kernel import (Array, Channel, DioTable, Group, Kernel, KernelCompileError,
                               Mailbox, OnCore, ParamTable, Slot, compile_kernel, comptime,
                               export, kernel)

__all__ = ["Array", "Channel", "DioTable", "Group", "Kernel", "KernelCompileError", "Mailbox",
           "OnCore", "ParamTable", "Slot", "compile_kernel", "comptime", "export", "kernel"]
