"""How standalone emulator runs end, on small hand-assembled programs."""
from __future__ import annotations

import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from tools.aic8800d80_emulator import CHIP_BASE, Aic8800D80Platform
    import unicorn  # noqa: F401
except (ImportError, SystemExit) as exc:
    raise unittest.SkipTest(f"emulator unavailable: {exc}")

CODE = 0x1A8
ENTRY = CHIP_BASE + CODE
RAM = 0x20010000


def run(halfwords, literals=(), behavior=None, budget=20000, regs=(), **kw):
    """Run Thumb halfwords; literals follow, word aligned."""
    body = struct.pack(f"<{len(halfwords)}H", *halfwords)
    body += b"\x00\xbf" * (len(body) % 4 // 2)
    body += struct.pack(f"<{len(literals)}I", *literals)
    image = bytes(CODE) + body + bytes(64)
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "test.bin"
        path.write_bytes(image)
        plat = Aic8800D80Platform(path, mmio_model={}, behavior_model=behavior or {})
    plat.counter_by_reads = 100
    from unicorn.arm_const import UC_ARM_REG_R0
    for k, v in regs:
        plat.mu.reg_write(UC_ARM_REG_R0 + k, v)
    opts = dict(sp=0x1A0000, spin_break=True, max_reexits=None, assert_stops=True)
    opts.update(kw)
    term, stats = plat.run(ENTRY, budget, **opts)
    return plat, term, stats


class RunEndings(unittest.TestCase):
    def test_finite_loop_is_left_alone(self):
        # movs r0,#200; 1: subs r0,#1; bne 1b; bx lr
        _, term, stats = run([0x20C8, 0x3801, 0xD1FD, 0x4770])
        self.assertEqual(term, "returned")
        self.assertEqual(stats["assists"], [])
        self.assertEqual(stats["instructions"], 1 + 2 * 200 + 1)

    def test_loop_with_memory_counter_is_left_alone(self):
        # The registers repeat; only memory advances.
        # 1: ldr r1,[r0]; adds r1,#1; str r1,[r0]; cmp r1,#50; mov r1,r0; bne 1b; bx lr
        plat, term, stats = run([0x6801, 0x3101, 0x6001, 0x2932, 0x4601, 0xD1F9, 0x4770],
                                regs=[(0, RAM)])
        self.assertEqual((term, stats["assists"]), ("returned", []))
        self.assertEqual(plat.mu.mem_read(RAM, 4), struct.pack("<I", 50))

    def test_loop_counting_in_a_float_register_is_left_alone(self):
        # vmov s0,#1; vmov s1,#1; vmov s2,#30; 1: vadd s0,s0,s1; vcmp s0,s2;
        # vmrs flags; bne 1b; bx lr   (no core register changes)
        _, term, stats = run([0xEEB7, 0x0A00, 0xEEF7, 0x0A00, 0xEEB3, 0x1A0E,
                              0xEE30, 0x0A20, 0xEEB4, 0x0A41, 0xEEF1, 0xFA10,
                              0xD1F8, 0x4770])
        self.assertEqual((term, stats["assists"]), ("returned", []))
        self.assertEqual(stats["instructions"], 3 + 4 * 29 + 1)

    def test_wait_on_memory_is_forced_and_recorded(self):
        # 1: ldr r1,[r0]; cmp r1,#0; beq 1b; bx lr
        _, term, stats = run([0x6801, 0x2900, 0xD0FC, 0x4770], regs=[(0, RAM)])
        self.assertEqual(term, "returned")
        self.assertEqual(stats["assists"], [{"kind": "wait", "pc": hex(ENTRY + 4), "n": 1}])

    def test_wait_is_not_broken_by_default(self):
        _, term, _ = run([0x6801, 0x2900, 0xD0FC, 0x4770], regs=[(0, RAM)],
                         spin_break=False, budget=500)
        self.assertEqual(term, "capped")

    def test_branch_to_self_halts(self):
        _, term, stats = run([0xE7FE])
        self.assertEqual(term, f"halted:{ENTRY:#x}")
        self.assertEqual(stats["assists"], [])

    def test_loop_without_exit_is_idle(self):
        # 1: nop; nop; b 1b
        _, term, _ = run([0xBF00, 0xBF00, 0xE7FC])
        self.assertEqual(term, f"idle:{ENTRY + 4:#x}")

    def test_event_loop_that_does_work_is_idle(self):
        # 1: ldr r2,[r1]; cmp r2,#0; beq 1b; adds r3,#1; b 1b
        _, term, stats = run([0x680A, 0x2A00, 0xD0FC, 0x3301, 0xE7FA],
                             regs=[(1, RAM)], budget=2_000_000)
        self.assertEqual(term, f"idle:{ENTRY + 4:#x}")
        self.assertEqual(stats["assists"][0]["n"], 4096)

    def test_assert_trap(self):
        self.assertEqual(run([0xDEFF])[1], "asserted")

    def test_null_call_returns_zero_and_is_recorded(self):
        # push {r4,lr}; movs r3,#0; movs r0,#7; blx r3; pop {r4,pc}
        plat, term, stats = run([0xB510, 0x2300, 0x2007, 0x4798, 0xBD10])
        self.assertEqual(term, "returned")
        self.assertEqual([a["kind"] for a in stats["assists"]], ["null_branch"])

    def test_poll_register_becomes_ready_without_help(self):
        reg = 0x40320000
        # ldr r0,=reg; 1: ldr r1,[r0]; lsls r1,r1,#31; bpl 1b; bx lr; nop
        _, term, stats = run([0x4802, 0x6801, 0x07C9, 0xD5FC, 0x4770, 0xBF00], [reg],
                             {hex(reg): {"behavior": {"type": "poll", "ready_mask": "0x1",
                                                      "reads_to_ready": 9}}})
        self.assertEqual((term, stats["assists"]), ("returned", []))

    def test_runaway_store_ends_as_wild(self):
        # 1: str r1,[r0]; adds r0,r0,r2; b 1b
        _, term, _ = run([0x6001, 0x1880, 0xE7FC], regs=[(0, 0x90000000), (2, 0x1000)])
        self.assertTrue(term.startswith("wild:"), term)


if __name__ == "__main__":
    unittest.main()
