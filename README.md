# AIC8800D80 Firmware Reconstruction

Readable C reconstructed from the firmware of the **AIC8800D80 WiFi/BT chip**:
four stripped ARM Thumb images of about 340 KB each. The binaries are the ground
truth. Every step from binary to C is mechanical (Hex-Rays decompilation plus
deterministic rewrite rules), and the result is checked by running it against
the original. LLMs only propose names and comments; they never write the C.

This is reverse engineering for compatibility and analysis. It is not vendor
source.

## Status

| | |
|---|---|
| Source tree | `src/`: 4,718 composed functions in four images, 75/75/75/32 modules |
| Links | all four images, full link, no undefined symbols |
| Behavior vs the original binary | 0 known differences over eight input vectors; 4,554 of 4,718 functions (96.5%) exercised and matching |
| Not fully compared | 156 functions that do not return within the budget (matching prefix only), 8 fragments of compiler-runtime routines (checked through their parents) |
| Emulator | runs all 4,674 functions of the original images to an explained end, and executes every mapped instruction: 47% by normal control flow, the rest only when steered there ([details](docs/EMULATOR.md)) |

"Matching" means identical peripheral writes, RAM and return value for the
vectors that were run. It is strong evidence, not a proof of equivalence, and
nothing here has been validated by flashing hardware. Details and caveats:
[`docs/FIDELITY_V26_VERDICT.md`](docs/FIDELITY_V26_VERDICT.md),
`metadata/fidelity_meter.json`.

## The images

| `src/` directory | Firmware file | What it is |
|---|---|---|
| `fmacfw_u02` | `fmacfw_8800d80_u02.bin` | FullMAC WiFi |
| `fmacfw_h_u02` | `fmacfw_8800d80_h_u02.bin` | FullMAC WiFi, `h` variant |
| `fmacfwbt_u02` | `fmacfwbt_8800d80_u02.bin` | FullMAC WiFi + Bluetooth |
| `lmacfw_rf_u02` | `lmacfw_rf_8800d80_u02.bin` | LowMAC / RF test |

The chip loads an image at `0x120000`. The reconstruction, its names and its
addresses use *analysis space*, `file offset + 0x100000`; add `0x20000` to get
the hardware address ([why](docs/RUNTIME_BASE_120000.md)).

## Quick start

Read the code: start in `src/<image>/modules/`, or `src/<image>/functions/` for
one file per function.

```bash
git clone https://github.com/GrecAndrei/aic8800d80-reconstruction.git
cd aic8800d80-reconstruction
make -C src check                 # compile all four (arm-none-eabi-gcc)

tools/fetch_firmware.sh           # original images, not stored in git
pip install unicorn capstone pyelftools
python3 tools/aic8800d80_emulator.py boot fmacfw_8800d80_u02
```

More commands: [`docs/RUNBOOK.md`](docs/RUNBOOK.md).

## Where things are

| Path | Contents |
|---|---|
| `src/` | the reconstruction (generated; see `src/README.md`) |
| `cmd/fwstruct/`, `internal/` | the Go tool that builds it |
| `tools/` | rewrite rules, emulator, linker, comparison tools ([catalog](tools/README.md)) |
| `metadata/` | recorded results and per-image facts |
| `docs/` | [documentation index](docs/README.md) |
| `artifacts/releases/` | published snapshots |
| `harness_v15` … `harness_v26` | earlier pipelines, frozen; v17 (naming), v19 (decompiler scripts), v25 and v26 still supply inputs |

Contributors and agents: read [`AGENTS.md`](AGENTS.md) for the rules.
