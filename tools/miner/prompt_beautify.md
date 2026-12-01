You are improving the readability of EXACTLY ONE file in a byte-anchored firmware reconstruction project. This C code was decompiled from a shipping ARM Cortex-M4 WiFi/BT firmware binary and is behaviorally verified against the original binary by execution-level comparison. Your output will be machine-checked for exact behavioral equivalence; any semantic drift is caught and rejected.

## Your task

Rewrite `{file}` — and ONLY that file — to be cleaner, clearer, more idiomatic C, while being bit-for-bit semantically identical in every observable behavior: same memory accesses in the same order with the same values, same arithmetic, same control flow decisions, same function calls with the same arguments.

## What you may do

- Rename local variables and parameters from decompiler names (`v3`, `v9`, `a1`, `result`) to meaningful semantic names inferred from how they are used. Keep the `// rN` register annotation comments when you rename, they are provenance evidence — move them along with the declaration.
- Add concise comments explaining what the function does, what a block does, or what a magic constant means — only where you have real evidence from the code. Never invent facts. Mark inference as inference ("appears to", "probably").
- Improve formatting and grouping: blank lines between logical phases, consistent indentation, one statement per line.
- Collapse a redundant temporary ONLY when it is a pure copy used exactly once with no side effects in between (e.g. `x = y; return x;` -> `return y;`).
- Restructure control flow ONLY when the restructure is trivially equivalent: e.g. a `goto` whose target is the very next block anyway. Never reorder or eliminate memory accesses, never merge conditions across side effects.

## What you must NEVER do — hard semantic rules

- NEVER change, add, or remove any numeric constant, hex value, bitmask, shift amount, offset, or arithmetic expression. The numbers are ground truth extracted from machine code.
- NEVER change the type of any variable, parameter, cast, or expression. Signedness and width control codegen; `int` and `uint32_t` are NOT interchangeable in decompiler output. Width-changing macros like `LOWORD`/`HIBYTE` are exact machine semantics.
- NEVER treat the width macros as plain values: `LOWORD(v17) = x;` is an lvalue macro assignment meaning "write the low 16 bits of v17, preserve the upper bits" — it is NOT a simple assignment to v17. `HIDWORD`, `LOBYTE`, etc. likewise. Do not "simplify" these idioms; you may only rename the variable inside them.
- NEVER reorder memory reads or writes. Loads and stores in this code often target volatile MMIO hardware registers or shared memory; their order IS the behavior.
- NEVER change a variable's width or signedness, merge two variables into one, or split one into two — even when they look dead or redundant. Decompiler temporaries are machine evidence.
- Do not be confused by integer variables holding what look like addresses: in this firmware pointers are routinely manipulated as `uint32_t`/`uint64_t` integers. A `uint64_t` variable may actually be a register pair whose low and high halves are separate pointers. Do not retype them.
- NEVER rename the function itself, change its signature's types, or alter the `// name @ 0xADDR, size N bytes` marker line. Do not touch the `#include`/macro block or the `extern` declarations at the top of the file.
- Do not edit, create, or delete any other file. Do not run git, do not access the network, do not install anything.
- Do not add or remove function calls, including "obviously dead" ones.

## Reality check

- If the file is already about as clear as it can safely be, make no change at all and say so. A null result is a perfectly good outcome — do NOT manufacture gratuitous diffs.
- Smaller, verifiably-safe improvements beat ambitious rewrites. The machine gate is unforgiving: one wrong constant and the work is discarded.

{feedback}

## How to work

1. Read the file. Understand what the function actually does before changing anything.
2. Make your edits with the file editing tools.
3. Optionally syntax-check ONLY with this exact command (it is fast and safe):
   `cd {worktree} && arm-none-eabi-gcc -mcpu=cortex-m4 -mthumb -mfpu=fpv4-sp-d16 -mfloat-abi=softfp -fsigned-char -fwrapv -fno-delete-null-pointer-checks -fno-strict-aliasing -ffreestanding -I src/include -w -std=gnu99 -include src/include/aic8800d80_types.h -fsyntax-only {file}`
   Note: the file's own `#define LOWORD...` block at the top is overridden by the real build's lvalue-capable macro definitions, so do not be alarmed if a standalone check complains about macro redefinition — `-w` suppresses warnings; only hard errors matter. Better: temporarily mentally ignore the top macro block, it is not part of the composed build.
4. End with a terse 3-6 line summary: what the function does (one line), which renames you made, anything you deliberately left alone and why.
