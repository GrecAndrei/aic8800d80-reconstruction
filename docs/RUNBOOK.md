# Runbook

## What you need

| For | Install |
|---|---|
| compiling and linking `src/` | `arm-none-eabi-gcc` with newlib |
| the emulator, sweep and coverage | Python 3.10+, `unicorn`, `capstone`, `pyelftools`, and the firmware (`tools/fetch_firmware.sh`) |
| comparing against the original | both of the above |
| composing | Go, plus the firmware |
| `tools/truth_lane_smoke.py` | also Clang and LLD |
| decompiling again | IDA Pro 9.3 with Hex-Rays at `$IDAT` (default `$HOME/ida-pro-9.3/idat`), 8 GB of disk |

## Common tasks

```bash
make -C src check                                   # compile the four images
go build -o bin/fwstruct ./cmd/fwstruct             # build the composer
bin/fwstruct compose                                # rebuild src/ from functions/
python3 tools/post_compose.py --check               # all rules at their fixed point
make -C src reproduce                               # fresh compose == tracked src/
python3 tools/full_link.py                          # link into build/full_link/
python3 tools/linked_recon_run.py --all             # 25 reference targets
python3 tools/linked_recon_run.py --corpus          # every function
python3 tools/fidelity_meter.py                     # eight vectors
python3 -m unittest discover -s tools -p 'test_*.py'
```

`make check` does not always notice that compose rewrote `main.c`. Touch the
file, compile, then link, or you will compare stale objects.

Emulator:

```bash
python3 tools/aic8800d80_emulator.py boot fmacfw_8800d80_u02
python3 tools/aic8800d80_emulator.py trace fmacfw_8800d80_u02 0x12d6a0
python3 tools/aic8800d80_emulator.py verify         # 25 reference targets
python3 tools/corpus_sweep.py --bootstate --jobs 4  # every function
python3 tools/coverage_explorer.py --jobs 4         # every instruction
```

## Decompile again

```bash
python3 harness_v19/scripts/make_elf.py
harness_v19/scripts/run_v19.sh fmacfw_8800d80_h_u02_bin both   # setup + decompile
```

The other images are `fmacfw_8800d80_u02_bin`, `fmacfwbt_8800d80_u02_bin` and
`lmacfw_rf_8800d80_u02_bin`. Databases go to `harness_v19/idb/` and take about
2 GB each; do not put them in a small `/tmp`.

## IDA setup

The raw image has no header, so `make_elf.py` wraps it as an ARM ELF with one
segment at `0x100000`. That is the *analysis* base used by all names and
addresses here; the chip loads the image at `0x120000`. The setup script
(`harness_v19/scripts/ida_setup_v19.py`) then:

1. makes the segment writable (read-only segments block data names)
2. extends it to `0x200000`, sparse, to cover zero-initialized data
3. adds a segment for the peripherals at `0x40000000-0x60000000`
4. applies register and function names, and function boundaries

If a function fails with `switch analysis failed`, its jump table only resolves
at the hardware base: use `harness_v19/scripts/ida_decompile_hwbase.py`.

### Hex-Rays quirks

- Output is **cached** — changes to symbols require re-decompile
- Use `idaapi.decompile(ea, flags=idaapi.DECOMP_NO_CACHE)` for fresh
- Output uses MSVC types (`__int64`, `_DWORD`, etc.) — needs post-processing
- `set_name` returns False for addresses outside any segment — add
  phantom segments first
- For BSS addresses, call `create_data()` BEFORE `set_name()`

### Common problems

- **`set_name` returns False:** the address is outside every segment.
- **Setup hangs at autoanalysis:** call `idaapi.auto_wait()` early.
- **`idaapi.get_inf_structure()` is missing:** use `ida_ida.get_inf_structure()`.

## Publish a release

1. Run the checks above and update the status in `README.md` and `AGENTS.md`.
2. Create `artifacts/releases/<name>/` with a `README.md`, and the tarball.
3. Add both with `git add -f`, and list them in `artifacts/releases/README.md`.
