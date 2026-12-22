# Reconstructed source

Readable C for the four firmware images. All of it is generated: to change
something, change the tool or rule that produces it and compose again
([`../PIPELINE.md`](../PIPELINE.md)).

```
src/
├── Makefile              check (compile), reproduce (compose again and diff), clean
├── include/
│   ├── aic8800d80_types.h           integer types and Hex-Rays helper macros
│   ├── aic8800d80_structs.h         inferred struct layouts
│   ├── aic8800d80_mmio.h            register addresses
│   └── aic8800d80_mmio_behavior.json   register behavior, used by the emulator
└── <image>/              fmacfw_u02, fmacfw_h_u02, fmacfwbt_u02, lmacfw_rf_u02
    ├── main.c            umbrella file: declarations, then includes the modules
    ├── modules/          the composed code, in 75 files (32 for lmacfw_rf_u02)
    ├── data.c            the image's data segment
    └── functions/        input to compose, one decompiled function per file
```

- **Read `modules/`.** That is the code that is compiled and compared.
- `functions/` holds 5,990 files for 4,724 distinct addresses: a function may
  have more than one decompilation. Compose uses one per address, preferring
  `*_sub_<ADDR>.c`. 4,718 functions end up in the composed source.
- `functions/` files do not compile on their own; compose rewrites decompiler
  idioms first.
- Addresses in names and comments are `file offset + 0x100000`. Add `0x20000`
  for the address on the chip.
- Function, struct and register names are inferred and may be wrong.

```bash
make -C src check        # needs arm-none-eabi-gcc
```
