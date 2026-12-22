# Documentation index

## Current

| Document | Subject |
|---|---|
| [`../README.md`](../README.md) | overview and status |
| [`../PIPELINE.md`](../PIPELINE.md) | how `src/` is built and checked |
| [`RUNBOOK.md`](RUNBOOK.md) | commands, IDA setup, common problems |
| [`REPO_LAYOUT.md`](REPO_LAYOUT.md) | what each directory is, what belongs in git |
| [`EMULATOR.md`](EMULATOR.md) | the emulator, how runs end, instruction coverage |
| [`MINER.md`](MINER.md) | beautification miner and its known issues |
| [`../AGENTS.md`](../AGENTS.md) | rules and detailed notes for agents |

## Evidence and analysis

| Document | Subject |
|---|---|
| [`FIDELITY_V26_VERDICT.md`](FIDELITY_V26_VERDICT.md) | reconstruction vs original, eight vectors |
| [`LINKED_CORPUS_COMPARISON.md`](LINKED_CORPUS_COMPARISON.md) | peripheral writes of every function, and the rules that came out of it |
| [`TRUTH_LANE_REVIEW_VERDICTS.md`](TRUTH_LANE_REVIEW_VERDICTS.md) | the 25 reference targets |
| [`BOOT_DIVERGENCE_ANALYSIS.md`](BOOT_DIVERGENCE_ANALYSIS.md) | boot differences and how they were resolved |
| [`OSAL_INT_EXIT_FORENSICS.md`](OSAL_INT_EXIT_FORENSICS.md) | a Unicorn read-hook defect |
| [`FULL_LINK_ANALYSIS.md`](FULL_LINK_ANALYSIS.md) | undefined symbols and how they were closed |
| [`RUNTIME_BASE_120000.md`](RUNTIME_BASE_120000.md) | why the load address is 0x120000 |
| [`MMIO_MAPPING.md`](MMIO_MAPPING.md) | how the register model was built |
| [`MMIO_REGISTER_DICTIONARY.md`](MMIO_REGISTER_DICTIONARY.md) | the 2,083 registers (generated) |
| [`ARITY_ANALYSIS.md`](ARITY_ANALYSIS.md) | recovering argument counts |

## Catalogs

[`tools/`](../tools/README.md) · [`cmd/`](../cmd/README.md) ·
[`cmd/fwstruct/`](../cmd/fwstruct/README.md) · [`internal/`](../internal/README.md) ·
[`src/`](../src/README.md) · [`inputs/`](../inputs/README.md) ·
[`metadata/`](../metadata/README.md) ·
[`artifacts/releases/`](../artifacts/releases/README.md)

## Historical

Kept for reference; commands and claims in them may no longer hold.

- [`PIPELINE_LEGACY.md`](PIPELINE_LEGACY.md): the v15–v25 pipelines
- [`WORKFLOW_LEGACY.md`](WORKFLOW_LEGACY.md): the `fwextract` workflow
- [`REBUILD_MILESTONE.md`](REBUILD_MILESTONE.md), [`../plan.md`](../plan.md),
  [`../PLAN_REORG.md`](../PLAN_REORG.md)
- [`notes/`](notes/): early triage notes
- `harness_v17/docs/*.md`: LLM-written subsystem descriptions
- the README in each `harness_v*/` directory
