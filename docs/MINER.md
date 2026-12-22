# Beautification miner

`tools/miner/miner.py` runs coding agents that rewrite files in
`src/<image>/functions/` for readability. Each edit passes quick text checks,
then a serial integrator composes, compiles, relinks and compares behavior on
branch `miner/beautify` before keeping it.

**Status (2026-12-22):** not running; the agent backend is unavailable. One
change has been accepted so far (`66dc14337`, on `origin/miner/beautify` only).

```bash
python3 tools/miner/miner.py scan      # build the queue
python3 tools/miner/miner.py run       # workers + integrator
python3 tools/miner/miner.py status
touch build/miner/STOP                 # finish current units, then exit
touch build/miner/HARDSTOP             # kill
```

State is in `build/miner/miner.db`.

## Known issues

Found by reviewing the four commits that added the miner. None is fixed. "Seen"
means reproduced in a throwaway repository, "read" means found in the code.
Fix 1 to 5 before the next run: each lets an unverified edit through or stops
the integrator.

1. **An interrupted integration gets committed unchecked** (seen). `STOP` waits
   120 s for the integrator, then exits; `HARDSTOP` and crashes do not wait. The
   half-integrated edit stays in the integrator worktree, and the next unit's
   `git add -A src metadata` commits it. Fix: reset the worktree on start.
2. **The integrator can die silently** (seen). Any exception, such as a
   subprocess timeout, ends its thread. The unit stays `integrating` and workers
   keep spending. Fix: catch per unit, requeue, and stop the fleet if it recurs.
3. **1,214 of 5,733 queued units are never compiled** (counted). Several files
   can describe one address and compose uses only one, so an edit to another
   passes every check without being tested. Fix: queue only the file compose uses.
4. **"Nothing ran" counts as a pass** (read). If every probe is `NOT_RUN`, the
   edit is committed as "PASS (8 vectors)". Fix: require one comparable vector.
5. **Some evidence downgrades are missed** (read). The ranking looks for
   `PREFIX`; the meter writes `PREFIX_MATCH` (and `INVALID_INPUT`). Fix: use the
   meter's names, and reject unknown ones.
6. **The quick checks accept changed operators** (seen). Turning `<` into `>=`
   or `+` into `-` passes them; only the behavioral comparison can catch it, and
   only on a path it runs. Fix: compare object code before and after.
7. **Rate-limit handling** (partly seen). A throttled session that exits with 0
   and no edit is recorded as a permanent `noop`; any other nonzero exit counts
   as a rate limit; exhausted quota is not told apart from throttling.
8. **Long probe output is cut at 8,000 characters** (seen), which makes the JSON
   unreadable and rejects the unit.
9. **Smaller ones** (read). After a rejection the old build is not restored, so
   the next baseline may come from the rejected one. A missing baseline skips the
   downgrade check. A failing `git commit` is ignored. A leftover `STOP` file
   ends the next run at once. A fresh clone starts `miner/beautify` from `main`
   and ignores `origin/miner/beautify`.

What held up: the quick checks accept all 5,990 unmodified files, and the one
accepted change did reach the composed source.
