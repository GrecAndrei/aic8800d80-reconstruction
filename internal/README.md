# Internal Packages

This directory contains shared Go packages used by the commands in `cmd/`.

## Packages

- `decompile/`: parser for the Hex-Rays output (`fwstruct`)
- `structs/`: struct recovery from access patterns (`fwstruct`)
- `types/`: fixes for Hex-Rays type mistakes (`fwstruct`)
- `llm/`: client for OpenAI-compatible models (`fwstruct names`)
- `ivt/`: vector table parsing and rewriting
- `extract/`: extraction and frontier logic
- `fileio/`: JSON, JSONL, bytes, and file-lock helpers
- `pipeline/`: shared pipeline coordination helpers
- `reconstruct/`: reconstruction descriptors, motif memory, transfer logic, and rebuild helpers
- `stats/`: aggregate statistics helpers

`extract/`, `pipeline/`, `reconstruct/` and `stats/` serve the earlier descriptor-driven
pipeline; `fwstruct` does not use them.
