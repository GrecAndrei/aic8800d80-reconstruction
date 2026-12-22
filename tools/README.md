# Tools

Python tools of the pipeline. Most accept `--help`. The Go tools are in
[`../cmd/`](../cmd/README.md).

## Inputs and decompilation

- `fetch_firmware.sh`: download the firmware images, pinned and md5-checked
- `convert_decompiled_to_functions.py`: decompiler output to `src/*/functions/`
- `rebuild_boot_entry.py`: the reset entry, from a hardware-base decompile
- `export_ida_*.py`, `refresh_ida_exports.py`, `ida_full_export.py`: IDA exports

## Building `src/`

- `post_compose.py`: runs every rewrite rule in order after `fwstruct compose`;
  `--check` verifies they are all at their fixed point. The rules are the many
  small `*_forward.py`, `*_frame.py`, `*_returns.py`, … files next to it, each
  documented at its top.
- `heal_composed.py`: general repairs of decompiler idioms
- `demonolithize.py`, `module_*.py`: split the composed source into modules
- `libmatch.py`, `libc_names.py`: identify compiler and libc routines
- `luna_*.py`: LLM name and comment proposals, and the rules that apply them

## Linking and comparing with the original

- `full_link.py`: link all four images without dropping anything
- `linked_recon_run.py`: compare peripheral writes, `--all` (25 targets) or
  `--corpus` (every function)
- `fidelity_meter.py`: compare writes, RAM and return value over eight vectors
- `fidelity_probe.py`, `meter_diff.py`: one function; two meter results
- `truth_lane_smoke.py`: quick check of the 25 targets with callees stubbed

## Emulator (original images)

See [`../docs/EMULATOR.md`](../docs/EMULATOR.md).

- `aic8800d80_emulator.py`: the platform; `header`, `boot`, `trace`, `verify`, `compare`
- `corpus_sweep.py`: run every function and record how it ends
- `coverage_explorer.py`: execute every reachable instruction and report how
- `mmio_harvest.py`, `mmio_classify.py`, `mmio_model_build.py`: build the
  register behavior model
- `capped_high_budget.py`, `spin_survey.py`: diagnostics for long runs

## Miner

- `miner/`: beautification agents and their checks; read
  [`../docs/MINER.md`](../docs/MINER.md) first

## Tests

```bash
python3 -m unittest discover -s tools -p 'test_*.py'
```

`test_pipeline_rules.py` needs `arm-none-eabi-gcc`; some tests skip themselves
when their inputs are missing.

## Legacy

`recon_cycle.py`, `smoke_learn_loop.py`, `update_smoke_checkpoints.py`,
`prune_cycle_artifacts.py`, `embedder.py`, `score_truth_lane*.py`,
`integrate_v15.py` belong to the earlier pipelines.
