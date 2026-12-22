#!/usr/bin/env python3
"""Execute every reachable instruction of the original firmware images.

The sweep (``corpus_sweep.py``) asks how each function *ends*; this tool asks
which instructions ever *ran*. It works in two steps.

1. Static inventory. Recursive descent from every known way into the code:
   the scan's function entries, the vector table, ``bl`` targets, ``tbb`` /
   ``tbh`` / ``ldr pc`` jump tables, function pointers stored in the image, and
   functions nothing refers to (found as prologues in the gaps that are left).

2. Execution on the emulator, in phases that give weaker and weaker evidence.
   Every instruction is credited to the strongest phase that executed it:

   natural   original control flow from a function entry (or reset) with
             synthetic arguments and booted globals
   assisted  as above, but after the emulator stepped in once: ended a wait for
             another core or an interrupt, or returned 0 from a null handler
   forced    conditional branches, IT predicates and jump-table cases were
             steered towards code that had not run yet. Calls execute; one that
             stalls, hangs or asserts is abandoned and returns 0 to its caller
   isolated  as forced, but every call returns 0 at once

   ``forced`` / ``isolated`` prove that the instruction executes on the CPU
   model and that the emulator copes with it. They do NOT prove that real
   inputs reach it.

An instruction inside an IT block counts only if its condition held. The one
exception, in ``isolated``: an instruction whose condition the block itself
always clears first is run without its condition.

Usage: python3 tools/coverage_explorer.py [--images a,b] [--jobs 4]
       [--report metadata/emulator_coverage.json]
"""
from __future__ import annotations

import argparse
import collections
import gc
import json
import multiprocessing
import random
import struct
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from capstone import CS_ARCH_ARM, CS_MODE_MCLASS, CS_MODE_THUMB, Cs  # noqa: E402
from capstone import arm_const as cs  # noqa: E402
from unicorn import UC_HOOK_MEM_WRITE  # noqa: E402
from unicorn.arm_const import (  # noqa: E402
    UC_ARM_REG_CPSR, UC_ARM_REG_R0, UC_ARM_REG_R4, UC_ARM_REG_R8, UC_ARM_REG_R9,
    UC_ARM_REG_R10, UC_ARM_REG_R11, UC_ARM_REG_SP,
)

from tools.aic8800d80_emulator import (  # noqa: E402
    CHIP_BASE, Aic8800D80Platform, load_function_table, load_mmio_behavior,
    load_mmio_model, resolve_image,
)
from tools.corpus_sweep import (  # noqa: E402
    COUNTER_TICKS_PER_READ, DATA_ARTIFACT_ENTRIES, HW_OFFSET,
    apply_bootstate, capture_bootstate,
)

IMAGES = ("fmacfw_8800d80_h_u02", "fmacfw_8800d80_u02",
          "fmacfwbt_8800d80_u02", "lmacfw_rf_8800d80_u02")
PHASES = ("natural", "assisted", "forced", "isolated")
INF = 1 << 30
STALL = 1000                # end a steered run (or call) after this many instructions without news
ARG_BUF = 0x20040000        # scratch SRAM handed out as pointer arguments


# --------------------------------------------------------------------------
# Static inventory
# --------------------------------------------------------------------------

class Insn:
    """What the explorer needs to know about one instruction."""
    __slots__ = ("size", "kind", "succ", "call", "cond", "text")

    def __init__(self, size, kind="", succ=(), call=None, cond=None, text=""):
        self.size = size    # bytes
        self.kind = kind    # "" plain, "b", "bcc", "table", "call", "ret", "it", "bad"
        self.succ = succ    # successors inside the function
        self.call = call    # direct call target
        self.cond = cond    # condition code inside an IT block
        self.text = text


def _writes_pc(i) -> bool:
    m = i.mnemonic
    if m.startswith(("pop", "ldm")):
        return any(o.type == cs.ARM_OP_REG and o.reg == cs.ARM_REG_PC for o in i.operands)
    if m.startswith(("ldr", "mov", "add")):
        return i.operands[0].type == cs.ARM_OP_REG and i.operands[0].reg == cs.ARM_REG_PC
    return False


class Inventory:
    """Static control-flow graph of one image."""

    def __init__(self, image: str):
        self.image = image
        self.code = resolve_image(f"{image}.bin").read_bytes()
        self.end = CHIP_BASE + len(self.code)
        self.md = Cs(CS_ARCH_ARM, CS_MODE_THUMB | CS_MODE_MCLASS)
        self.md.detail = True
        # Code behind a call that never comes back is a literal pool. Which
        # functions never return is only known once the code is decoded, so
        # repeat until the answer is stable.
        self.noreturn: set[int] = set()
        while True:
            self._build()
            found = {r for r in self.roots if r in self.block and not self._returns(r)}
            if found <= self.noreturn:
                break
            self.noreturn |= found

    def _returns(self, entry: int) -> bool:
        for b in self.reach(entry):
            i = self.insns[self.block[b][-1]]
            if i.kind in ("ret", "bad") or (i.kind == "table" and not i.succ):
                return True
        return False

    def _build(self) -> None:
        self.insns: dict[int, Insn] = {}
        self.half: dict[int, int] = {}      # halfword -> owning instruction
        self.roots: dict[int, str] = {}     # entry -> how it was found
        self.pool: set[int] = set()         # halfwords read as literals / tables
        self.unresolved: list[str] = []     # computed jumps without a known table
        # Everything added, in order, so that a wrong guess can be undone.
        self._new_insns: list[int] = []
        self._new_roots: list[int] = []
        self._new_pool: list[int] = []
        self._collect()

    def u16(self, a):
        return struct.unpack_from("<H", self.code, a - CHIP_BASE)[0]

    def u32(self, a):
        return struct.unpack_from("<I", self.code, a - CHIP_BASE)[0]

    def inside(self, a) -> bool:
        return CHIP_BASE + 0x1A8 <= a < self.end - 1

    def _collect(self) -> None:
        artifacts = {a + HW_OFFSET for i, a in DATA_ARTIFACT_ENTRIES}
        for a, _ in load_function_table(self.image):
            if a not in artifacts:
                self.add_root(a, "scan")
        for off in range(4, 0x100, 4):
            w = self.u32(CHIP_BASE + off)
            if w & 1 and self.inside(w - 1):
                self.add_root(w - 1, "vector")
        # Pointers and unreferenced functions only count inside the span that
        # called code occupies: read-only data follows it.
        # (``bl`` only: routines that run from RAM are called by pointer.)
        last = max(i.call for i in self.insns.values()
                   if i.call is not None and i.text.startswith("bl "))
        self.code_end = last
        while self.code_end in self.insns or self.code_end in self.pool:
            i = self.insns.get(self.code_end)
            self.code_end += i.size if i else 2
        while True:
            n = len(self.insns)
            for a in range(CHIP_BASE, self.end - 3, 4):
                if (a in self.half and a not in self.pool):
                    continue
                w = self.u32(a)
                if w & 1 and self.inside(w - 1) and w < self.code_end:
                    self.add_root(w - 1, "pointer", probe=True)
            for a in range(CHIP_BASE + 0x1A8, self.code_end, 2):
                if a in self.half or a in self.pool:
                    continue
                hw = self.u16(a)
                if (hw & 0xFF00) == 0xB500 or (hw == 0xE92D and self.u16(a + 2) & 0x4000):
                    self.add_root(a, "unreferenced", probe=True)
                elif a - 2 not in self.half or self.u16(a - 2) == 0xBF00:
                    # An unused variant that shares another function's tail
                    # (compiler runtime). Constants would run into the *start*
                    # of the next function instead.
                    self.add_root(a, "unreferenced", probe=True, merge=True)
            if len(self.insns) == n:
                break
        self._blocks()

    def add_root(self, a: int, how: str, probe: bool = False,
                 merge: bool = False) -> None:
        if a in self.roots:
            return
        if probe:
            # A guess: it must decode to the end without running into anything
            # that contradicts it.
            if self.half.get(a, a) != a or a in self.pool:
                return
            known = a in self.insns
            if merge and (known or not self._is_short_variant(a)):
                return
            if not known:
                mark = [len(self._new_insns), len(self._new_roots),
                        len(self._new_pool), len(self.unresolved)]
                ok = self._descend(a, strict=True)
                if ok and merge:
                    new = self._new_insns[mark[0]:]
                    fresh = set(new)
                    into = {t for p in new if self.insns[p].kind != "b"
                            for t in self.insns[p].succ if t not in fresh}
                    ok = not any(t in self.roots for t in into)
                if not ok:
                    self._undo(mark)
                    return
        else:
            self._descend(a)
        self.roots[a] = how

    def _is_short_variant(self, a: int) -> bool:
        """Straight to a return, or in at most six instructions to known code,
        without anything that looks like data."""
        for n in range(40):
            if a in self.half:
                return n <= 6 and self.half[a] == a
            if a in self.pool or not self.inside(a) or not self.u16(a) \
                    or CHIP_BASE <= self.u32(a & ~3) < 0x200000:
                return False
            i = next(self.md.disasm(self.code[a - CHIP_BASE:a - CHIP_BASE + 4], a), None)
            if i is None:
                return False
            if self.u16(a) == 0x4770 or (self.u16(a) & 0xFF00) == 0xBD00:
                return n >= 2
            b = self._direct(a)
            if b is not None and not b[1] and not b[2]:
                return n <= 6 and self.half.get(b[0]) == b[0]
            a += i.size
        return False

    def _undo(self, mark: list[int]) -> None:
        for pc in self._new_insns[mark[0]:]:
            for h in range(pc, pc + self.insns.pop(pc).size, 2):
                del self.half[h]
        for x in self._new_roots[mark[1]:]:
            self.roots.pop(x, None)
        self.pool.difference_update(self._new_pool[mark[2]:])
        del self._new_insns[mark[0]:], self._new_roots[mark[1]:], self._new_pool[mark[2]:]
        del self.unresolved[mark[3]:]

    def _data(self, lo: int, hi: int) -> None:
        for h in range(lo, hi, 2):
            if h not in self.pool:
                self.pool.add(h)
                self._new_pool.append(h)

    def _descend(self, entry: int, strict: bool = False) -> bool:
        work = [entry]
        while work:
            pc = work.pop()
            it: list[int] = []
            while pc not in self.insns:
                bad = not self.inside(pc) or pc in self.half
                i = None if bad else next(
                    self.md.disasm(self.code[pc - CHIP_BASE:pc - CHIP_BASE + 4], pc), None)
                if i is None:
                    if strict:
                        return False
                    if self.inside(pc) and pc not in self.half:
                        self._put(pc, Insn(2, "bad", text="undecodable"))
                    break
                rec, targets, falls = self._classify(i, it)
                if strict and (rec.kind == "bad" or any(
                        self.half.get(t, t) != t or not self.inside(t) for t in targets)):
                    return False
                self._put(pc, rec)
                work.extend(targets)
                if rec.call is not None and rec.call not in self.roots:
                    self.roots[rec.call] = "call"
                    self._new_roots.append(rec.call)
                    work.append(rec.call)
                if not falls:
                    break
                pc += rec.size
        return True

    def _put(self, pc: int, rec: Insn) -> None:
        self.insns[pc] = rec
        self._new_insns.append(pc)
        for h in range(pc, pc + rec.size, 2):
            self.half[h] = pc

    def _classify(self, i, it: list[int]) -> tuple[Insn, list[int], bool]:
        """(record, extra targets to follow, falls through)."""
        pc, size = i.address, i.size
        nxt = pc + size
        text = f"{i.mnemonic} {i.op_str}".strip()
        m = i.mnemonic.split(".")[0]
        hw = self.u16(pc)
        if (hw & 0xFF00) == 0xBF00 and hw & 0xF:
            first, mask = (hw >> 4) & 0xF, hw & 0xF
            n = 4 - ((mask & -mask).bit_length() - 1)
            it[:] = [first] + [(first & 0xE) | ((mask >> (4 - k)) & 1) for k in range(1, n)]
            # Capstone lists the conditions itself; this keeps them as numbers.
            return Insn(size, "it", (nxt,), cond=tuple(it), text=text), [], True
        cond = it.pop(0) if it else None
        if cond == 14:
            cond = None
        for o in i.operands:
            if o.type == cs.ARM_OP_MEM and o.mem.base == cs.ARM_REG_PC and not o.mem.index:
                lit = ((pc + 4) & ~3) + o.mem.disp
                self._data(lit, lit + (8 if m in ("ldrd", "vldr") else 4))
        if m == "adr" and ((pc + 4) & ~3) + i.operands[1].imm not in self.half:
            lit = ((pc + 4) & ~3) + i.operands[1].imm
            if self.inside(lit) and not lit & 3:
                self._data(lit, lit + 8)    # a constant, or the head of a table
        if m == "udf":
            return Insn(size, "bad", cond=cond, text=text), [], False
        direct = self._direct(pc)
        if direct is not None:
            target, call, conditional = direct
            if call:
                back = target not in self.noreturn
                return (Insn(size, "call", (nxt,) if back or cond is not None else (),
                             call=target, cond=cond, text=text), [], back or cond is not None)
            if conditional or cond is not None:
                return (Insn(size, "bcc" if conditional else "b", (target, nxt), cond=cond,
                             text=text), [target], True)
            return Insn(size, "b", (target,), text=text), [target], False
        if m == "blx":
            target = self._constant(i.operands[0].reg, pc)
            return (Insn(size, "call", (nxt,), call=target, cond=cond, text=text), [], True)
        if m in ("tbb", "tbh"):
            t = self._byte_table(nxt, 1 if m == "tbb" else 2, pc)
            return Insn(size, "table", tuple(t), text=text), t, False
        if m == "bx" or _writes_pc(i):
            t = []
            if m == "ldr" and i.operands[1].mem.index:
                base = self._table_base(i, pc)
                t = self._word_table(base, self._table_limit(pc)) if base else []
                if not t:
                    self.unresolved.append(f"0x{pc:x} {text}")
                return Insn(size, "table", tuple(t), text=text), t, False
            if m == "ldr" and i.operands[1].mem.base == cs.ARM_REG_PC and cond is None:
                # Long-branch veneer (to routines that run from RAM).
                w = self.u32(((pc + 4) & ~3) + i.operands[1].mem.disp)
                if w & 1 and self.inside(w - 1):
                    return Insn(size, "b", (w - 1,), text=text), [w - 1], False
            if m in ("mov", "add"):
                self.unresolved.append(f"0x{pc:x} {text}")
            succ = (nxt,) if cond is not None else ()
            return Insn(size, "ret", succ, cond=cond, text=text), [], cond is not None
        return Insn(size, "", (nxt,), cond=cond, text=text), [], True

    def _constant(self, reg: int, pc: int) -> int | None:
        """Function address a ``blx reg`` calls if a literal set reg just before."""
        a = pc
        for _ in range(12):
            a = self.half.get(a - 2)
            if a is None or self.insns[a].kind in ("b", "table", "ret", "call"):
                return None
            j = next(self.md.disasm(self.code[a - CHIP_BASE:a - CHIP_BASE + 4], a), None)
            if j is None or not j.operands or j.operands[0].type != cs.ARM_OP_REG \
                    or j.operands[0].reg != reg or j.mnemonic.startswith(("cmp", "str", "tst")):
                continue
            o = j.operands[-1]
            if j.mnemonic.startswith("ldr") and o.type == cs.ARM_OP_MEM \
                    and o.mem.base == cs.ARM_REG_PC and not o.mem.index:
                w = self.u32(((a + 4) & ~3) + o.mem.disp)
                if w & 1 and self.inside(w - 1):
                    return w - 1
            return None
        return None

    def _direct(self, pc: int) -> tuple[int, bool, bool] | None:
        hw = self.u16(pc)
        if (hw & 0xF800) == 0xF000 and (self.u16(pc + 2) & 0xD000) == 0xD000:
            h2 = self.u16(pc + 2)
            sg, j1, j2 = (hw >> 10) & 1, (h2 >> 13) & 1, (h2 >> 11) & 1
            imm = (((1 ^ j1 ^ sg) << 23) | ((1 ^ j2 ^ sg) << 22)
                   | ((hw & 0x3FF) << 12) | ((h2 & 0x7FF) << 1))
            return pc + 4 + imm - (sg << 24), True, False
        b = Aic8800D80Platform._branch(_ImageView(self.code), pc)
        return None if b is None else (b[0], False, b[2])

    def _byte_table(self, base: int, width: int, pc: int) -> list[int]:
        # Entries run until the first case body: the compiler puts the table
        # right behind the branch and the cases after it.
        limit = self._table_limit(pc)
        out, lo, a = [], self.end, base
        while a < lo and (limit is None or len(out) < limit):
            v = self.code[a - CHIP_BASE] if width == 1 else self.u16(a)
            t = base + 2 * v
            if t < base or not self.inside(t):
                break
            out.append(t)
            lo = min(lo, t)
            a += width
        self._data(base, a)
        return sorted(set(out))

    def _table_limit(self, pc: int) -> int | None:
        """N+1 from the ``cmp rX, #N`` guarding the table branch, if near."""
        a = pc
        for _ in range(8):
            a = self.half.get(a - 2)
            if a is None:
                return None
            hw = self.u16(a)
            if (hw & 0xF800) == 0x2800:
                return (hw & 0xFF) + 1
            if (hw & 0xFFF0) == 0xF1B0 and (self.u16(a + 2) & 0x8F00) == 0x0F00:
                return (self.u16(a + 2) & 0xFF) + 1
        return None

    def _table_base(self, i, pc: int) -> int | None:
        """Address of the table a ``ldr pc, [rB, rI, lsl #2]`` reads."""
        reg = i.operands[1].mem.base
        if reg == cs.ARM_REG_PC:
            return ((pc + 4) & ~3) + i.operands[1].mem.disp
        a = pc
        for _ in range(6):      # the compiler sets rB with ``adr`` just before
            a = self.half.get(a - 2)
            if a is None:
                return None
            j = next(self.md.disasm(self.code[a - CHIP_BASE:a - CHIP_BASE + 4], a), None)
            if j is not None and j.mnemonic.startswith("adr") and j.operands[0].reg == reg:
                return ((a + 4) & ~3) + j.operands[1].imm
        return None

    def _word_table(self, base: int, limit: int | None) -> list[int]:
        out, a, lo = [], base, self.end
        while self.inside(a) and a < lo and (limit is None or len(out) < limit):
            w = self.u32(a)
            if not w & 1 or not self.inside(w - 1):
                break
            out.append(w - 1)
            if w - 1 > base:
                lo = min(lo, w - 1)
            self._data(a, a + 4)
            a += 4
        return sorted(set(out))

    # -- blocks and components ---------------------------------------------
    def _blocks(self) -> None:
        """Split into basic blocks; group them into call-free components."""
        leaders = {r for r in self.roots if r in self.insns}
        for a, i in self.insns.items():
            if i.kind in ("b", "bcc", "table", "ret", "it", "call"):
                # A call ends a block: what follows runs only if it returns.
                leaders.update(t for t in i.succ if t in self.insns)
            if i.kind == "it":
                leaders.add(a)
        self.block_of: dict[int, int] = {}
        self.block: dict[int, list[int]] = {}
        for lead in leaders:
            pcs, pc = [], lead
            while pc in self.insns and (pc == lead or pc not in leaders):
                pcs.append(pc)
                self.block_of[pc] = lead
                i = self.insns[pc]
                if i.kind in ("b", "bcc", "table", "ret", "bad", "call") or not i.succ:
                    break
                pc += i.size
            self.block[lead] = pcs
        self.succ = {b: tuple(t for t in self.insns[p[-1]].succ if t in self.block)
                     for b, p in self.block.items()}
        self.pred: dict[int, list[int]] = collections.defaultdict(list)
        for b, ts in self.succ.items():
            for t in ts:
                self.pred[t].append(b)
        self.comp: dict[int, int] = {}
        self.members: dict[int, list[int]] = {}
        for b in sorted(self.block):
            if b in self.comp:
                continue
            todo, group = [b], []
            self.comp[b] = b
            while todo:
                x = todo.pop()
                group.append(x)
                for y in (*self.succ[x], *self.pred[x]):
                    if y not in self.comp:
                        self.comp[y] = b
                        todo.append(y)
            self.members[b] = group
        self.entries: dict[int, list[int]] = collections.defaultdict(list)
        for r in sorted(self.roots):
            if r in self.comp:
                self.entries[self.comp[r]].append(r)

    def reach(self, entry: int) -> set[int]:
        seen, todo = {entry}, [entry]
        while todo:
            for t in self.succ[todo.pop()]:
                if t not in seen:
                    seen.add(t)
                    todo.append(t)
        return seen

    def gaps(self) -> dict:
        """What the bytes of the code span are that no instruction claims."""
        kinds: collections.Counter = collections.Counter()
        runs, a = [], CHIP_BASE + 0x1A8
        while a < self.code_end:
            if a in self.half:
                kinds["code"] += 2
            elif a in self.pool:
                kinds["literals_and_tables"] += 2
            elif self.u16(a) in (0x0000, 0xBF00, 0xFFFF):
                kinds["padding"] += 2
            else:
                kinds["other"] += 2
                if runs and runs[-1][1] == a:
                    runs[-1][1] = a + 2
                else:
                    runs.append([a, a + 2])
            a += 2
        big = sorted(runs, key=lambda r: r[0] - r[1])[:40]
        return {"bytes": dict(kinds),
                "largest_other": [f"0x{lo:x}-0x{hi:x}" for lo, hi in big]}


class _ImageView:
    """Lets the emulator's branch decoder run without a platform."""
    def __init__(self, image: bytes):
        self.image = image


# --------------------------------------------------------------------------
# Execution
# --------------------------------------------------------------------------

def _holds(cond: int, cpsr: int) -> bool:
    n, z, c, v = (cpsr >> 31) & 1, (cpsr >> 30) & 1, (cpsr >> 29) & 1, (cpsr >> 28) & 1
    r = (z, c, n, v, c and not z, n == v, n == v and not z, True)[cond >> 1]
    return bool(r) != bool(cond & 1) if cond < 14 else True


# NZCV values that make each even condition code true / false.
_FLAGS = {k: (next(f for f in range(16) if _holds(k, f << 28)),
              next(f for f in range(16) if not _holds(k, f << 28)))
          for k in range(0, 14, 2)}


# What a callee preserves: r4-r11 and the stack pointer (last).
_SAVED = (*range(UC_ARM_REG_R4, UC_ARM_REG_R4 + 4), UC_ARM_REG_R8, UC_ARM_REG_R9,
          UC_ARM_REG_R10, UC_ARM_REG_R11, UC_ARM_REG_SP)


class Driver:
    """Observes a run and, in the forced phases, steers it."""

    def __init__(self, inv: Inventory, covered: set[int], force: bool, isolate: bool,
                 stuck: set[int] = frozenset()):
        self.stuck = stuck                      # blocks steering cannot complete
        self.visited: set[int] = set()
        self.inv, self.covered = inv, covered
        self.force, self.isolate = force, isolate
        self.hit: list[tuple[int, int]] = []    # (pc, trace position)
        self.seen: set[int] = set()
        self.dist: dict[int, dict[int, int]] = {}
        self.code_dirty_at: int | None = None
        self.off_map: collections.Counter = collections.Counter()
        self.news_at = 0
        self._called: int | None = None
        self._primed = -1
        self._stepped = -1
        self.frames: list[tuple] = []   # callers of the running function
        self.bails = 0
        self.plat = None

    def attach(self, plat) -> None:
        self.plat = plat
        plat.steer = self
        inv = self.inv

        def on_write(uc, access, address, size, value, user):
            if self.code_dirty_at is None and any(
                    h in inv.half for h in range(address & ~1, address + size, 2)):
                new = (value & ((1 << 8 * size) - 1)).to_bytes(size, "little")
                if bytes(uc.mem_read(address, size)) != new:
                    self.code_dirty_at = len(plat._trace)
        plat.mu.hook_add(UC_HOOK_MEM_WRITE, on_write, begin=CHIP_BASE + 0x1A8,
                         end=max(inv.half) + 1)

    def mark(self, pc: int) -> None:
        if pc not in self.seen:
            self.seen.add(pc)
            self.visited.add(self.inv.block_of.get(pc))
            self.hit.append((pc, len(self.plat._trace)))
            if self.force and pc not in self.covered:
                self.covered.add(pc)
                self.news_at = self.plat.insn_count
                self.bails = 0
                b = self.inv.block_of.get(pc)
                if b is not None:
                    self.dist.pop(self.inv.comp[b], None)

    def distances(self, comp: int) -> dict[int, int]:
        """Steps from each block of a component to the nearest unexecuted code."""
        d = self.dist.get(comp)
        if d is None:
            inv, cov = self.inv, self.covered
            layer = [b for b in inv.members[comp]
                     if b not in self.stuck and any(p not in cov for p in inv.block[b])]
            d = dict.fromkeys(layer, 0)
            n = 0
            while layer:
                n += 1
                nxt = []
                for b in layer:
                    for p in inv.pred.get(b, ()):
                        if p not in d:
                            d[p] = n
                            nxt.append(p)
                layer = nxt
            self.dist[comp] = d
        return d

    def __call__(self, uc, pc: int):
        ins = self.inv.insns.get(pc)
        if self.force and self.plat.insn_count - self.news_at > STALL:
            back = self._bail(uc)
            if back is None:
                self.plat._halted = "stalled"
                uc.emu_stop()
            return back
        if self.frames and pc == self.frames[-1][0] \
                and uc.reg_read(UC_ARM_REG_SP) == self.frames[-1][1][-1]:
            self.frames.pop()
        if self._called is not None:
            ret, self._called = self._called, None
            if pc != ret:
                uc.reg_write(UC_ARM_REG_R0, 0)
                return ret
        if ins is None:
            self.off_map[pc] += 1
            return None
        if ins.kind == "it":
            if self.force and self._primed != pc:
                flags = self._choose_flags(pc, ins)
                if flags is not None:
                    cpsr = int(uc.reg_read(UC_ARM_REG_CPSR)) & 0x0FFFFFFF
                    uc.reg_write(UC_ARM_REG_CPSR, cpsr | flags << 28)
                    self._primed = pc
                    return pc               # re-enter with the new flags
            self._primed = -1
            self.mark(pc)
            return None
        # (Unicorn only reports an instruction in an IT block if its condition
        # holds.)
        if ins.cond is not None:
            stepped = self._stepped == pc
            if stepped:
                self._stepped = -1
            if not stepped and not _holds(ins.cond, int(uc.reg_read(UC_ARM_REG_CPSR))):
                return None
            after = self.inv.insns.get(pc + ins.size)
            if self.isolate and pc in self.covered and pc + ins.size not in self.covered \
                    and after is not None and after.cond == ins.cond:
                # This instruction changes the flags the next one depends on.
                # Re-enter at the next one: that also ends the IT block, so it
                # runs unconditionally.
                self._stepped = pc + ins.size
                return pc + ins.size
        self.mark(pc)
        if not self.force:
            return None
        if ins.kind == "call":
            if self.isolate:
                self._called = pc + ins.size
            elif ins.succ:
                self.frames.append((pc + ins.size,
                                    tuple(uc.reg_read(r) for r in _SAVED)))
            return None
        if ins.kind == "bad" or ins.succ == (pc,):
            return self._bail(uc)       # assert trap / abort hang
        if (ins.kind == "bcc" and ins.cond is None) or ins.kind == "table":
            d = self.distances(self.inv.comp[self.inv.block_of[pc]])
            best = min(ins.succ, key=lambda t: d.get(t, INF), default=None)
            if best is not None and d.get(best, INF) < INF:
                self.plat._trace.append(pc)
                self.plat._last_pc = pc
                return best
        return None

    def _bail(self, uc) -> int | None:
        """Abandon the running call: return 0 to the nearest caller that still
        has code to run. None if there is none."""
        self.bails += 1
        while self.frames and self.bails < 50:
            ret, regs = self.frames.pop()
            b = self.inv.block_of.get(ret)
            if b is None or self.distances(self.inv.comp[b]).get(b, INF) == INF:
                continue
            for reg, val in zip(_SAVED, regs):
                uc.reg_write(reg, val)
            uc.reg_write(UC_ARM_REG_R0, 0)
            self.news_at = self.plat.insn_count
            return ret
        return None

    def _choose_flags(self, pc: int, ins: Insn):
        """NZCV for an IT block: towards conditional code that has not run."""
        inv, cov = self.inv, self.covered
        first = ins.cond[0] & 0xE
        if first == 14:
            return None
        want: collections.Counter = collections.Counter()
        a = pc + ins.size
        last = None
        for _ in ins.cond:
            i = inv.insns.get(a)
            if i is None:
                return None
            if a not in cov and i.cond is not None:
                want[i.cond & 1] += 1
            last, a = (a, i), a + i.size
        if want:
            side = want.most_common(1)[0][0]
        else:
            lpc, li = last
            if li.kind not in ("b", "ret") or li.cond is None:
                return None
            d = self.distances(inv.comp[inv.block_of[pc]])
            stay = d.get(a, INF)
            go = d.get(li.succ[0], INF) if li.kind == "b" else INF
            if stay == go:
                return None
            side = (li.cond & 1) if go < stay else 1 - (li.cond & 1)
        return _FLAGS[first][side]


_W: dict = {}


def _init_worker(image: str, inv: Inventory, boot: dict) -> None:
    _W.update(image=image, inv=inv, boot=boot, model=load_mmio_model(),
              behavior=load_mmio_behavior(), path=resolve_image(f"{image}.bin"),
              runs=0)
    gc.collect()
    gc.freeze()     # leave the inventory shared with the parent


def _platform(boot: bool = True):
    # A platform and its hooks refer to each other and hold tens of megabytes
    # that Python's collector does not see: free the previous ones promptly.
    _W["runs"] = _W.get("runs", 0) + 1
    if _W["runs"] % 8 == 0:
        gc.collect()
    plat = Aic8800D80Platform(_W["path"], mmio_model=_W["model"],
                              behavior_model=_W["behavior"])
    plat.counter_by_reads = COUNTER_TICKS_PER_READ
    if boot:
        apply_bootstate(plat.mu, _W["boot"])
    return plat


def _args(plat, vector: int, entry: int) -> None:
    """Synthetic arguments. 0: all zero, 1: small numbers, 2: zeroed buffers,
    3+: buffers and globals-sized scratch filled with seeded random data."""
    mu = plat.mu
    if vector == 0:
        return
    rnd = random.Random(entry * 31 + vector)
    for k in range(4):
        buf = ARG_BUF + k * 0x4000
        if vector == 1:
            val = k + 1
        elif vector == 2:
            val = buf
        else:
            # Words that are small numbers, pointers to further buffers, or noise.
            words = [rnd.choice((rnd.randrange(8), rnd.randrange(256),
                                 ARG_BUF + rnd.randrange(16) * 0x1000,
                                 rnd.getrandbits(32))) for _ in range(0x400)]
            mu.mem_write(buf, struct.pack("<1024I", *words))
            val = buf if rnd.random() < 0.7 else rnd.choice(
                (rnd.randrange(16), rnd.randrange(4096), rnd.getrandbits(32)))
        mu.reg_write(UC_ARM_REG_R0 + k, val)


def _result(drv: Driver, plat, term: str, name: str) -> dict:
    cut = drv.code_dirty_at if drv.code_dirty_at is not None else INF
    first = plat._first_assist if plat._first_assist is not None else INF
    return {
        "clean": [p for p, at in drv.hit if at < min(cut, first)],
        "assisted": [p for p, at in drv.hit if first <= at < cut],
        "off_map": list(drv.off_map)[:50] if drv.code_dirty_at is None else [],
        "dirty": drv.code_dirty_at is not None,
        "term": term.split(":")[0],
        "run": name,
    }


def _natural(job: tuple[int, int, int]) -> dict:
    entry, vector, budget = job
    plat = _platform(boot=entry != 0)
    drv = Driver(_W["inv"], set(), False, False)
    drv.attach(plat)
    ivt = plat.ivt()
    if entry == 0:
        plat.console_input.extend(b"\r\nhelp\r\n?\r\n")
        entry = ivt["reset_vector"]
    else:
        _args(plat, vector, entry)
    term, _ = plat.run(entry, budget, sp=ivt["stack_pointer"], spin_break=True,
                       max_reexits=None, assert_stops=True)
    return _result(drv, plat, term, f"0x{job[0]:x}/{vector}")


def _steered(job: tuple[int, bool, bytes, int]) -> dict:
    """Drive one entry until it yields nothing new."""
    entry, isolate, packed, budget = job
    inv: Inventory = _W["inv"]
    covered = set(struct.unpack(f"<{len(packed) // 4}I", packed))
    got: set[int] = set()
    terms: collections.Counter = collections.Counter()
    off: set[int] = set()
    zone = [p for b in inv.reach(entry) for p in inv.block[b]]
    dry = 0
    stuck: set[int] = set()
    while dry < 2 and any(p not in covered for p in zone):
        plat = _platform()
        _args(plat, 2 + dry, entry)
        # ``covered`` is per attempt: code only run after the firmware
        # overwrote itself must stay wanted.
        drv = Driver(inv, set(covered), True, isolate, stuck)
        drv.attach(plat)
        term, _ = plat.run(entry, budget, sp=plat.ivt()["stack_pointer"],
                           spin_break=True, max_reexits=None, assert_stops=True)
        res = _result(drv, plat, term, "")
        terms[res["term"]] += 1
        off.update(res["off_map"])
        new = set(res["clean"] + res["assisted"]) - covered
        covered |= new
        got |= new
        dry += 1
        if new:
            dry = 0
        else:
            # Went through these blocks and could not finish them. Stop aiming
            # at them, so that they do not hide what lies further away.
            failed = {b for b in drv.visited - {None} - stuck
                      if any(p not in covered for p in inv.block[b])}
            if failed:
                stuck |= failed
                dry = 0
    return {"new": sorted(got), "terms": dict(terms), "off_map": sorted(off)[:50]}


def _share(pool, jobs: int, inv: Inventory, starts: list[int], level: dict[int, str],
           isolate: bool, budget: int):
    """Run ``_steered`` on every start, handing each job what is known by then."""
    todo, running = collections.deque(starts), []
    while todo or running:
        while todo and len(running) < jobs + 2:
            e = todo.popleft()
            if all(p in level for b in inv.reach(e) for p in inv.block[b]):
                continue
            packed = struct.pack(f"<{len(level)}I", *level)
            running.append(pool.apply_async(_steered, ((e, isolate, packed, budget),)))
        done = [r for r in running if r.ready()]
        running = [r for r in running if not r.ready()]
        for r in done:
            yield r.get()
        if not done:
            time.sleep(0.005)


def explore(image: str, jobs: int, vectors: int, budget: int) -> dict:
    t0 = time.time()
    inv = Inventory(image)
    say = lambda s: print(f"[{image} {time.time() - t0:5.0f}s] {s}", file=sys.stderr, flush=True)
    say(f"{len(inv.insns)} instructions, {len(inv.roots)} entries, "
        f"{len(inv.members)} components")
    boot = capture_bootstate(image, 50000)
    level: dict[int, str] = {}
    off: collections.Counter = collections.Counter()
    terms: dict[str, collections.Counter] = {p: collections.Counter() for p in PHASES}
    want = set(inv.insns)
    with multiprocessing.get_context("fork").Pool(jobs, _init_worker, (image, inv, boot)) as pool:
        todo = [(0, 0, 3_000_000)] + [(e, v, budget) for v in range(vectors)
                                      for e in sorted(inv.roots) if e in inv.insns]
        soft: set[int] = set()
        for r in pool.imap_unordered(_natural, todo, chunksize=8):
            level.update(dict.fromkeys(r["clean"], "natural"))
            soft.update(r["assisted"])
            off.update(r["off_map"])
            terms["natural"][r["term"]] += 1
        for p in soft:
            level.setdefault(p, "assisted")
        say(f"natural {sum(v == 'natural' for v in level.values())}, "
            f"assisted {len(level) - sum(v == 'natural' for v in level.values())}")
        for phase, isolate in (("forced", False), ("isolated", True)):
            while True:
                left = want - set(level)
                comps = {inv.comp[inv.block_of[p]] for p in left if p in inv.block_of}
                starts = [e for c in sorted(comps) for e in inv.entries[c]
                          if any(p in left for b in inv.reach(e) for p in inv.block[b])]
                before = len(level)
                for r in _share(pool, jobs, inv, starts, level, isolate, budget):
                    for p in r["new"]:
                        level.setdefault(p, phase)
                    off.update(r["off_map"])
                    terms[phase].update(r["terms"])
                say(f"{phase}: {len(starts)} entries, {sum(terms[phase].values())} runs, "
                    f"{len(want - set(level))} left")
                if len(level) == before or not want - set(level):
                    break
    left = sorted(want - set(level))
    counts = collections.Counter(level.values())
    return {
        "image": image,
        "instructions": len(want),
        **{p: counts[p] for p in PHASES},
        "unreached": len(left),
        "unreached_list": [{"address": f"0x{p:x}", "text": inv.insns[p].text,
                            "condition": inv.insns[p].cond} for p in left],
        "entries": dict(collections.Counter(inv.roots.values())),
        "unresolved_jumps": inv.unresolved,
        "code_span": inv.gaps(),
        "executed_outside_inventory": [f"0x{p:x}" for p, _ in off.most_common(200)],
        "terminations": {p: dict(c) for p, c in terms.items() if c},
        "elapsed_s": round(time.time() - t0, 1),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--images", default=",".join(IMAGES))
    ap.add_argument("--jobs", type=int, default=4, help="worker processes")
    ap.add_argument("--vectors", type=int, default=5, help="argument vectors per entry")
    ap.add_argument("--max-insns", type=int, default=30000, help="budget per run")
    ap.add_argument("--report", default=None, help="write the JSON report here")
    ap.add_argument("--inventory-only", action="store_true")
    args = ap.parse_args()
    reports = []
    for image in args.images.split(","):
        if args.inventory_only:
            inv = Inventory(image)
            r = {"image": image, "instructions": len(inv.insns),
                 "blocks": len(inv.block),
                 "entries": dict(collections.Counter(inv.roots.values())),
                 "bad": [f"0x{a:x} {i.text}" for a, i in inv.insns.items() if i.kind == "bad"][:20],
                 "unresolved_jumps": inv.unresolved, "code_span": inv.gaps()}
        else:
            r = explore(image, args.jobs, args.vectors, args.max_insns)
        reports.append(r)
    if args.report:
        Path(args.report).write_text(json.dumps({"images": reports}, indent=1) + "\n")
    for r in reports:
        if args.inventory_only:
            print(json.dumps(r, indent=1))
            continue
        n = r["instructions"]
        print(f"{r['image']}: {n} instructions, "
              + ", ".join(f"{p} {r[p]} ({100 * r[p] / n:.1f}%)" for p in PHASES)
              + f", unreached {r['unreached']} ({r['elapsed_s']:.0f}s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
