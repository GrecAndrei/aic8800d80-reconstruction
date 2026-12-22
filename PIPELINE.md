# Pipeline

One pipeline turns the four firmware images into `src/`. The older layered
pipelines (v15–v25) are described in
[`docs/PIPELINE_LEGACY.md`](docs/PIPELINE_LEGACY.md).

```
inputs/firmware/*.bin
   │  Hex-Rays decompilation            harness_v19/scripts/
   ▼
one C file per function                 src/<image>/functions/
   │  fwstruct compose                  cmd/fwstruct/
   │    dedupe by address, bind calls to the address the binary calls,
   │    materialize the data segment
   │  tools/post_compose.py             ordered mechanical rewrite rules
   ▼
src/<image>/main.c + modules/ + data.c
   │  make -C src check                 compiles
   │  tools/full_link.py                links, no undefined symbols
   │  tools/linked_recon_run.py         same peripheral writes as the original
   │  tools/fidelity_meter.py           same writes, RAM and result, 8 vectors
   ▼
artifacts/releases/
```

## 1. Decompile

IDA needs the raw image wrapped as an ELF: `harness_v19/scripts/make_elf.py`,
then `harness_v19/scripts/run_v19.sh <image> both`. Functions whose jump tables
only resolve at the hardware base are decompiled there and shifted back
(`harness_v19/scripts/ida_decompile_hwbase.py`,
`tools/convert_decompiled_to_functions.py`). Setup notes are in the
[runbook](docs/RUNBOOK.md#ida-setup).

## 2. Name

Names for anonymous functions come from an LLM (`harness_v17/naming_src.py`,
GLM-5.3) and are cached in `harness_v17/names/`. A later batch
(`tools/luna_batch.py`) proposes better names and comments; only high-confidence
renames are applied, by mechanical rules. A name is a guess about purpose. Some
are wrong, so do not treat one as evidence of what a function does.

## 3. Compose

```bash
go build -o bin/fwstruct ./cmd/fwstruct
bin/fwstruct compose          # writes src/, then runs tools/post_compose.py
make -C src reproduce         # a fresh compose must equal the tracked src/
```

Always compose all images together: a single-image compose corrupts
`metadata/luna_renames.json`. Several function files can describe the same
address; compose keeps one, preferring the `sub_<ADDR>` file. Edits to the
others have no effect.

`tools/post_compose.py` holds the ordered list of rewrite rules. Each fixes one
class of decompiler error, proven against the machine code, and has a `--check`
mode.

## 4. Verify

| Check | Question it answers |
|---|---|
| `make -C src check` | does it compile? |
| `python3 tools/full_link.py` | does it link with nothing missing? |
| `python3 tools/linked_recon_run.py --all` | do the 25 truth-lane targets write the same peripheral values in the same order? |
| `python3 tools/linked_recon_run.py --corpus` | the same, for every function |
| `python3 tools/fidelity_meter.py` | same writes, RAM and return value over eight input vectors? |
| `python3 tools/corpus_sweep.py --bootstate` | how does every function of the *original* end in the emulator? |
| `python3 tools/coverage_explorer.py` | which instructions of the *original* does the emulator execute? |

The last two test the emulator, not the reconstruction
([`docs/EMULATOR.md`](docs/EMULATOR.md)).

## 5. Beautify (experimental, not running)

`tools/miner/` has coding agents tidy function files and accepts a change only
if the relinked image still behaves the same. A review found gaps in those
checks. Read [`docs/MINER.md`](docs/MINER.md) before using it.
