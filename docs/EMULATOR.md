# Emulator

`tools/aic8800d80_emulator.py` runs the original firmware images on Unicorn with
a Cortex-M4 CPU model, loaded at the hardware base `0x120000`. Registers come from
`src/include/aic8800d80_mmio.h`; how status registers react is described in
`src/include/aic8800d80_mmio_behavior.json` ([how it was built](MMIO_MAPPING.md)).

```bash
tools/fetch_firmware.sh
pip install unicorn capstone pyelftools
python3 tools/aic8800d80_emulator.py boot fmacfw_8800d80_u02
python3 tools/aic8800d80_emulator.py verify           # 25 reference functions
python3 tools/corpus_sweep.py --bootstate --jobs 4    # how does every function end?
python3 tools/coverage_explorer.py --jobs 4           # does every instruction run?
```

Each worker needs about 200 MB.

## Two modes

**Plain** (`run()` defaults) is used by `boot`, `trace`, `verify` and by every
comparison with the reconstruction. It never leaves a wait loop.

**Standalone** (`spin_break=True`) is used by the sweep and the coverage tool. A
function started on its own waits for things that never happen: an interrupt, the
other core, a key press. In this mode the emulator steps in, by strict rules, and
records each time it does in `stats["assists"]`:

| Assist | When |
|---|---|
| `wait` | The run is provably stuck: at the same backward branch, registers, memory and device state are identical three times in a row, or only time has passed for 200 iterations. The loop is left through its own exit condition. |
| `null_branch` | A call through a pointer that was never set returns 0. |
| `assert_skip` | A `udf #255` assert is skipped (only if asserts are not set to end the run). |

## How a run ends

| Result | Meaning |
|---|---|
| `returned` | back to the caller |
| `asserted` | the firmware's own assert trap |
| `halted:<pc>` | `b .`, the firmware's abort hang |
| `idle:<why>` | waiting for work, with no way out: `wfi`, console input (`rx`), a loop without an exit, or an event loop whose wait was already ended 4,096 times |
| `wild:<addr>` | touched 64 pages where the chip has no memory; hardware would fault |
| `capped`, `exited`, `fault` | the emulator did not get it to an end |

The last row is the emulator's own failure count.

## Sweep: how every function ends

| Image | Functions | Returned | …without help | Asserted | Halted | Idle | Wild | Emulator failures |
|---|---|---|---|---|---|---|---|---|
| fmacfw_h | 1,272 | 1,099 | 1,066 | 156 | 4 | 8 | 5 | **0** |
| fmacfw | 1,273 | 1,100 | 1,067 | 156 | 4 | 8 | 5 | **0** |
| fmacfwbt | 1,274 | 1,102 | 1,069 | 156 | 4 | 7 | 5 | **0** |
| lmacfw_rf | 855 | 838 | 697 | 6 | 5 | 5 | 1 | **0** |
| **all** | 4,674 | 4,139 | 3,899 | 474 | 17 | 28 | 16 | **0** |

Each distinct function address once, zero arguments, globals as left by 50,000
instructions of boot, budget of 25 million instructions. The longest runs, RF
calibration in `lmacfw_rf`, need 20 million. "Without help" means returned with
no assist. Recorded in `metadata/emulator_sweep.json`.

## Coverage: does every instruction run?

`tools/coverage_explorer.py` first maps the code: function entries, the vector
table, call targets, jump tables, function pointers, long-branch veneers and
functions nothing refers to. The map accounts for all but about 70 bytes per
image of the code area; the rest is constants, tables and padding. It then
executes that map and credits each instruction to the strongest kind of run that
reached it:

| Image | Instructions | Natural | Assisted | Forced | Isolated | Unreached |
|---|---|---|---|---|---|---|
| fmacfw_h | 92,943 | 40,235 (43.3%) | 1,461 (1.6%) | 51,235 (55.1%) | 12 (0.0%) | **0** |
| fmacfw | 93,027 | 40,467 (43.5%) | 1,477 (1.6%) | 51,071 (54.9%) | 12 (0.0%) | **0** |
| fmacfwbt | 93,108 | 40,448 (43.4%) | 1,384 (1.5%) | 51,263 (55.1%) | 13 (0.0%) | **0** |
| lmacfw_rf | 54,745 | 29,128 (53.2%) | 2,735 (5.0%) | 22,679 (41.4%) | 203 (0.4%) | **0** |
| **all** | 333,823 | 150,278 (45.0%) | 7,057 (2.1%) | 176,248 (52.8%) | 240 (0.1%) | **0** |

- **natural**: normal control flow from a function entry or reset, with made-up
  arguments
- **assisted**: the same, after a `wait` or `null_branch` assist
- **forced**: branches, conditions and jump-table cases were steered towards code
  that had not run. Calls execute; one that gets stuck returns 0
- **isolated**: as forced, but calls return 0 immediately

**Forced and isolated do not show that real inputs reach the code**, or that it
behaves correctly there. They show that the instruction decodes, executes, and
that the emulator copes. Only the natural column says something about behavior,
and even that rests on synthetic arguments. The way to raise it is realistic
input: received frames, descriptor rings, host commands.

Recorded, with any unreached instructions, in `metadata/emulator_coverage.json`.

## Device rules read from the code

Most register behavior was classified by an LLM from access patterns. Three
rules were read from the firmware's own instructions and are kept in
`DISASM_BEHAVIOR` in `tools/mmio_model_build.py`:

| Register | Behavior |
|---|---|
| `0x40032014` | console input: bit 0 is set while a byte waits in `0x40032000`. Feed bytes through `platform.console_input` |
| `0x40509010` | calibration comparator: bit 3 flips when the 7-bit code in bits 10–16 passes a trim point. The trim value (64) is an assumption |
| `0x40342200` | RF measurement: bit 0 reports completion |

The last two are marked `standalone`: they act only in standalone mode, so the
recorded comparisons between original and reconstruction are unaffected.

## Known limits

- No radio, DMA, interrupts or second core. Code that needs them runs only with
  assists or steering.
- Unicorn 2.1.4 can lose a `pop {pc}` when a read hook is active
  ([details](OSAL_INT_EXIT_FORENSICS.md)).
- Unicorn reports an instruction in an IT block only if its condition holds, and
  cannot stop inside such a block.
