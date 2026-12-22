# Repository layout

| Path | Contents | In git? |
|---|---|---|
| `src/` | the reconstruction: per-function files, modules, headers | yes |
| `cmd/`, `internal/` | Go tools; `fwstruct` is the one in use | yes |
| `tools/` | Python tools: rewrite rules, emulator, link, comparison | yes |
| `tools/miner/` | beautification miner | yes |
| `metadata/` | recorded results, name tables, per-image facts | yes |
| `docs/` | documentation | yes |
| `inputs/` | `inputs/firmware/*.bin` comes from `tools/fetch_firmware.sh` | not the `.bin` files |
| `bin/` | compiled Go tools | yes, added with `-f` |
| `artifacts/releases/` | published snapshots and tarballs; the emulator reads function names from the v26 one | yes, added with `-f` |
| `extracted_kernel/` | notes on the RivieraWaves kernel names in the strings | yes |
| `build/` | link output, miner state | no |
| `extraction_out/` | working output; a few reference files are tracked | mostly not |
| `analysis/`, `tmp/` | scratch | no |

## Harness directories

Earlier pipelines, frozen. Do not extend them. Some still feed the current one:

| Directory | What it was | Still used for |
|---|---|---|
| `harness_v15/` | synthesis from traces | location of the untracked API keys |
| `harness_v16/` | LLM-written C, abandoned | nothing |
| `harness_v17/` | naming with LLM tools | `names/`, `naming_src.py`, `oracle.py` |
| `harness_v19/` | Hex-Rays decompilation | the IDA scripts |
| `harness_v20/`–`harness_v24/` | struct recovery in Python | nothing; `fwstruct` replaced them |
| `harness_v25/` | first `fwstruct` output | `out/*_funcs.jsonl`, the function table |
| `harness_v26/` | byte-faithful baseline and ledger (`fwhybrid`) | nothing |

## Keep out of git

- `harness_v15/keys/`: API keys, never
- raw firmware (`*.bin`), object files, Python bytecode
- IDA databases (`*.i64`, `*.id0`, …): about 2 GB each, reproducible
- `harness_v19/decompiled/`, `harness_v19/idb/`, `harness_v*/log/`

Generated files (`src/<image>/main.c`, `modules/`, `data.c`) are tracked but
never edited by hand: change the rule or the tool, then compose again.
