#!/usr/bin/env python3
"""Full-corpus emulator sweep: run every function in all 4 images.

For each function in the fwstruct scan (harness_v25/out/*_funcs.jsonl), boot
a fresh platform and run the function at hardware base (chip addr =
scan addr + HW_OFFSET) up to ``--max-insns``. Classify each run as
returned / asserted / halted / idle / wild / capped / exited / fault, records every
``assists`` entry (a forced wait-loop exit, a null call that returned 0), and
summarizes:

  - how many functions execute cleanly under the behavioral MMIO model
  - which fault, and on what (unknown MMIO page, null context slot, ...)
  - which cap (deep loop, poll never ready, OS-style wait)

The 25 truth-lane targets are the curated gate; this sweep is the corpus-wide
coverage check that finds gaps the curated set misses (an unmapped MMIO page
the behavior model didn't classify, an extra boot-ROM slot, etc.).

Faults are bucketed by (fault_address page, fault_pc page) so novel gaps are
visible in aggregate instead of as 5,000 individual rows.

``--boot-first`` boots the image once (50k insns by default), snapshots every
mapped region, and runs each function against a restored copy of that booted
state with behavioral counters reset. This quantifies how many standalone
faults are boot-state dependencies. Measured on the current model it makes
things WORSE overall (lmac_rf: 932 -> 605 returned): booting eliminates the
allocator's `udf #255` trap (INSN_INVALID_other 83 -> 3) but exposes ~120 new
null-callbacks, because boot-populated globals point into structures whose
function-pointer fields the 50k-insn boot has not yet installed. So the
standalone fresh-platform mode is the cleaner null-context measurement, and
boot-first is a diagnostic that the residual faults are context dependencies,
not MMIO gaps.

``--bootstate`` is the targeted middle path: boot once (``--boot-insns``),
record every write the boot makes to the persistent global-region islands
(the low ``0x182000-0x184000`` / ``0x186000-0x18a000`` / ``0x192000-0x193000``
pages where the firmware keeps its runtime globals), and inject exactly those
writes into each fresh function platform. This gives the allocator its valid
heap head (``0x182b60`` -> a negative-magic node in the image data) and the
boot callback table without dragging in the partially-populated SRAM structs
that make ``--boot-first`` regress. Functions that previously died on the
allocator's ``udf #255`` assert instead run real logic and cap at a legitimate
OS wait, so ``--bootstate`` converts the largest fault bucket into the cap
class. (Diagnostic of runtime-global dependencies, not an MMIO gap.)
"""

from __future__ import annotations

import argparse
import gc
import json
import multiprocessing
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.aic8800d80_emulator import (  # noqa: E402
    Aic8800D80Platform,
    HW_OFFSET,
    IMAGE_NAMES,
    SCAN_GLOB,
    load_mmio_behavior,
    load_mmio_model,
    load_function_table,
    resolve_image,
)

# The longest legitimate runs, RF calibration loops in lmacfw_rf, need 20M.
DEFAULT_CAP = 25_000_000

# How a run can end. ``asserted`` / ``halted`` / ``idle`` are the firmware's own
# end states (assert trap, abort hang, waiting for work) and ``wild`` is a bus
# fault on hardware (a copy through a pointer standalone memory lacks); ``capped``,
# ``exited`` and ``fault`` mean the emulator did not get it to one.
TERMINATIONS = ("returned", "asserted", "halted", "idle", "wild",
                "capped", "exited", "fault")
PAGE = 0x1000

# Regions the platform maps (mirrors _map_memory in the emulator).
_MAPPED_REGIONS = [
    (0x120000, 0x180000 - 0x120000),        # primary image + BSS window
    (0x180000, 0x20000),                    # stack under the IVT SP
    (0x20000000, 0x80000),                  # main SRAM
    (0x21000000, 0x10000),                  # heap
    (0x20080000 & ~0xFFF, 0x1000),          # boot-ROM stub page
    (0x0, 0x1000),                          # low boot-ROM page (seeded slots)
    (0xDEADC000, 0x1000),                   # return sentinel page
]


def snapshot_memory(mu) -> list[tuple[int, bytes]]:
    """Dump every mapped region's bytes for later restore."""
    out = []
    for base, size in _MAPPED_REGIONS:
        try:
            out.append((base, mu.mem_read(base, size)))
        except Exception:
            continue
    return out


def restore_memory(mu, snapshot: list[tuple[int, bytes]]) -> None:
    """Restore previously snapshotted region bytes."""
    for base, data in snapshot:
        try:
            mu.mem_write(base, data)
        except Exception:
            continue


# The global-region window the firmware keeps its runtime globals in (the low
# end of the 0x180000-0x1a0000 "stack" region). Pages written here during boot
# are globals as long as they sit BELOW the deepest SP the boot reaches; pages
# at/above that line are pure stack scratch. The exact island floor differs per
# image (fmac images start at 0x182000, lmac_rf at 0x180000), so the capture is
# adaptive: it records writes in this whole window and then drops everything at
# or above the minimum SP observed during the boot.
BOOTSTATE_WINDOW = (0x180000, 0x1a0000)

# Scan artifacts: fwstruct registered a "function" on a string/crypto pool
# (no real code). Identified individually from corpus faults.
DATA_ARTIFACT_ENTRIES = {
    ("sub_12F954", 0x12F954),  # lmac_rf: log string "val - ShortGI en"
}


def capture_bootstate(image: str, boot_insns: int) -> dict[int, tuple[int, int]]:
    """Boot the image and record the persistent global-region writes.

    Returns {address: (size, value)}: every write the boot makes to the
    global-region window strictly BELOW the deepest SP it reached (so stack
    scratch is excluded). This gives the allocator its heap head, the boot
    callback slots, and the log/config globals WITHOUT the partially-populated
    SRAM structs that full-restore boot-first drags in.
    """
    from unicorn import UC_HOOK_MEM_WRITE
    import unicorn.arm_const as _ac

    lo, hi = BOOTSTATE_WINDOW
    img_path = resolve_image(f"{image}.bin")
    model = load_mmio_model()
    plat = Aic8800D80Platform(img_path, mmio_model=model)
    plat.function_table = load_function_table(image)
    ivt = plat.ivt()
    writes: dict[int, tuple[int, int]] = {}
    min_sp = [ivt["stack_pointer"]]

    def on_write(uc, access, address, size, value, user_data):
        if lo <= address < hi:
            writes[address] = (size, value & 0xFFFFFFFF)
            sp = plat.mu.reg_read(_ac.UC_ARM_REG_SP)
            if sp < min_sp[0]:
                min_sp[0] = sp
        return True

    h = plat.mu.hook_add(UC_HOOK_MEM_WRITE, on_write)
    plat.run(ivt["reset_vector"], boot_insns, sp=ivt["stack_pointer"])
    plat.mu.hook_del(h)
    # Drop everything at/above the deepest stack touch (stack scratch).
    cutoff = min_sp[0]
    return {a: v for a, v in writes.items() if a < cutoff}


def apply_bootstate(mu, bootstate: dict[int, tuple[int, int]]) -> None:
    """Write a captured bootstate dict into a fresh platform."""
    for addr, (size, value) in bootstate.items():
        try:
            mu.mem_write(addr, int(value).to_bytes(size, "little"))
        except Exception:
            continue


# Ticks a modeled hardware counter advances per read, as in the linked-run
# comparison: delays end after a few polls instead of burning the budget.
COUNTER_TICKS_PER_READ = 100

_W: dict = {}


def _init_worker(image: str, max_insns: int, bootstate: dict | None,
                 snapshot: list | None) -> None:
    _W.update(image=image, max_insns=max_insns, bootstate=bootstate,
              snapshot=snapshot, model=load_mmio_model(),
              behavior=load_mmio_behavior(),
              table=load_function_table(image),
              path=resolve_image(f"{image}.bin"))
    _W["names"] = dict(_W["table"])
    gc.collect()
    gc.freeze()


def _run_one(chip: int) -> dict:
    # A platform and its hooks refer to each other and hold tens of megabytes
    # that Python's collector does not see: free the previous ones promptly.
    _W["runs"] = _W.get("runs", 0) + 1
    if _W["runs"] % 8 == 0:
        gc.collect()
    plat = Aic8800D80Platform(_W["path"], mmio_model=_W["model"],
                              behavior_model=_W["behavior"])
    plat.counter_by_reads = COUNTER_TICKS_PER_READ
    if _W["snapshot"] is not None:
        restore_memory(plat.mu, _W["snapshot"])
    elif _W["bootstate"] is not None:
        apply_bootstate(plat.mu, _W["bootstate"])
    term, stats = plat.run(chip, _W["max_insns"], sp=plat.ivt()["stack_pointer"],
                           spin_break=True, max_reexits=None, assert_stops=True)
    return {
        "image": _W["image"],
        "name": _W["names"].get(chip, f"sub_{chip - HW_OFFSET:X}"),
        "address": hex(chip),
        "termination": term,
        "assists": stats["assists"],
        "instructions": stats["instructions"],
        "fault": stats.get("fault") or "",
        "fault_pc": stats.get("fault_pc"),
        "fault_access": stats.get("fault_access"),
        "fault_address": stats.get("fault_address"),
        "mmio_reads": stats["mmio_reads"],
        "mmio_writes": stats["mmio_writes"],
    }


def sweep_image(image: str, max_insns: int, every: int, out_path: Path,
                boot_first: bool = False, boot_insns: int = 50000,
                bootstate: bool = False, jobs: int = 1) -> dict:
    scan = Path(str(SCAN_GLOB).format(image))
    if not scan.is_file():
        raise SystemExit(f"no function scan for image {image!r}: {scan}")
    # The scan lists some addresses under two names; run each address once.
    artifacts = {a + HW_OFFSET for _, a in DATA_ARTIFACT_ENTRIES}
    entries = sorted({a for a, _ in load_function_table(image)} - artifacts)
    start = time.time()

    snap = boot = None
    if boot_first:
        plat = Aic8800D80Platform(resolve_image(f"{image}.bin"), mmio_model=load_mmio_model())
        ivt = plat.ivt()
        plat.run(ivt["reset_vector"], boot_insns, sp=ivt["stack_pointer"])
        snap = snapshot_memory(plat.mu)
    elif bootstate:
        boot = capture_bootstate(image, boot_insns)

    init = (image, max_insns, boot, snap)
    if jobs > 1:
        with multiprocessing.Pool(jobs, _init_worker, init) as pool:
            rows = list(pool.imap(_run_one, entries[::every], chunksize=4))
    else:
        _init_worker(*init)
        rows = [_run_one(a) for a in entries[::every]]

    with out_path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, sort_keys=True) + "\n")

    kinds = Counter(r["termination"].split(":")[0] for r in rows)
    pages = Counter(int(r["fault_address"], 16) & ~(PAGE - 1) for r in rows
                    if r["termination"] == "fault" and r["fault_address"])
    return {
        "image": image,
        "functions": len(entries),
        "sampled": len(rows),
        **{k: kinds[k] for k in TERMINATIONS},
        # Returned without the emulator stepping in for missing context.
        "returned_unassisted": sum(r["termination"] == "returned" and not r["assists"]
                                   for r in rows),
        "elapsed_s": round(time.time() - start, 1),
        "boot_first": boot_first,
        "bootstate": bootstate,
        "fault_pages": [{"page": hex(p), "n": n} for p, n in pages.most_common(15)],
    }


def image_line(s: dict) -> str:
    ends = " ".join(f"{k}={s[k]}" for k in TERMINATIONS)
    return (f"{s['image']} functions={s['functions']} {ends} "
            f"unassisted={s['returned_unassisted']} ({s['elapsed_s']:.0f}s)")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--images", nargs="*", default=list(IMAGE_NAMES),
                    help="images to sweep (default: all)")
    ap.add_argument("--max-insns", type=int, default=DEFAULT_CAP)
    ap.add_argument("--every", type=int, default=1,
                    help="only run every Nth function (sampling)")
    ap.add_argument("--out", default="/tmp/opencode/corpus_sweep",
                    help="output directory")
    ap.add_argument("--boot-first", action="store_true",
                    help="boot the image once, then run every function "
                         "against the booted state (heap/globals initialized)")
    ap.add_argument("--bootstate", action="store_true",
                    help="boot once, capture only the persistent global-region "
                         "writes, and inject them into each fresh function run "
                         "(allocator heap head + callback slots, no SRAM structs)")
    ap.add_argument("--boot-insns", type=int, default=50000,
                    help="instructions for the --boot-first/--bootstate boot")
    ap.add_argument("--jobs", type=int, default=4,
                    help="worker processes (about 150 MB each)")
    args = ap.parse_args()

    if args.boot_first and args.bootstate:
        ap.error("--boot-first and --bootstate are mutually exclusive")

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    summaries = []
    for img in args.images:
        out = out_dir / f"{img}.jsonl"
        s = sweep_image(img, args.max_insns, args.every, out,
                        boot_first=args.boot_first, boot_insns=args.boot_insns,
                        bootstate=args.bootstate, jobs=args.jobs)
        summaries.append(s)
        mode = ("boot-first" if args.boot_first
                else "bootstate" if args.bootstate else "standalone")
        print(f"[sweep:{mode}] {image_line(s)}", file=sys.stderr)
        for fp in s.get("fault_pages", [])[:6]:
            print(f"    fault@page {fp['page']}: {fp['n']}", file=sys.stderr)

    (out_dir / "summary.json").write_text(json.dumps(summaries, indent=2))
    print(json.dumps(summaries, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
