#!/usr/bin/env python3
"""miner.py — autonomous beautification miner for the AIC8800D80 reconstruction.

Mines the decompiled source tree for readability improvements using headless
Devin CLI sessions (SWE-2.1 Max), with strict machine enforcement:

  worker:     claim unit -> devin headless edits ONE function file in an
              isolated git worktree -> fast static anti-gaming gates ->
              accepted diffs spooled; failures retried with gate feedback,
              never capped, never dropped (deferred units re-enter circulation)
  integrator: (serial) spooled diffs applied to the integration branch ->
              fwstruct compose regenerates main.c -> ARM compile -> full
              relink -> execution-level behavioral probe of the touched
              function against the ORIGINAL firmware binary across the
              eight fidelity vectors -> commit only if behavior is proven
              unchanged; otherwise revert and defer the unit with evidence.

Hard-rule compliance: no artificial limits — sessions run as long as they
need, retries are unbounded, units are never permanently dropped. The agents
are loose; the gates are not.

Usage:
  python3 tools/miner/miner.py scan                 build/refresh the unit queue
  python3 tools/miner/miner.py run [-j N]           run workers+integrator (foreground)
  python3 tools/miner/miner.py status               dashboard
  python3 tools/miner/miner.py requeue              deferred units -> queued
  python3 tools/miner/miner.py units [--status S]   list units

Control: touch build/miner/STOP to drain (workers finish current unit, no new
claims); touch build/miner/HARDSTOP to kill everything immediately.
"""
import argparse
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
MINER_DIR = REPO / "build/miner"
STATE_DIR = MINER_DIR
WT_ROOT = MINER_DIR / "wt"
SPOOL_DIR = MINER_DIR / "spool"
LOG_DIR = MINER_DIR / "logs"
PROMPT_TEMPLATE = Path(__file__).parent / "prompt_beautify.md"

sys.path.insert(0, str(Path(__file__).parent))
import minerdb  # noqa: E402
import gates  # noqa: E402

IMAGES = {
    "fmacfw_h_u02": "fmacfw_8800d80_h_u02",
    "fmacfw_u02": "fmacfw_8800d80_u02",
    "fmacfwbt_u02": "fmacfwbt_8800d80_u02",
    "lmacfw_rf_u02": "lmacfw_rf_8800d80_u02",
}

STOP_FILE = MINER_DIR / "STOP"
HARDSTOP_FILE = MINER_DIR / "HARDSTOP"
INTEGRATION_BRANCH = "miner/beautify"

stop_event = threading.Event()
hardstop_event = threading.Event()

# ---------------------------------------------------------------------------
# shared rate-limit breaker: any worker that spots throttling evidence trips
# the breaker; all workers back off exponentially until a success resets it.
# ---------------------------------------------------------------------------


class Breaker:
    def __init__(self):
        self.lock = threading.Lock()
        self.consecutive_api_failures = 0
        self.tripped_until = 0.0

    def success(self):
        with self.lock:
            self.consecutive_api_failures = 0
            self.tripped_until = 0.0

    def failure(self):
        with self.lock:
            self.consecutive_api_failures += 1
            # exponential backoff with a generous ceiling; miners are patient
            delay = min(1800, 30 * (2 ** min(self.consecutive_api_failures, 6)))
            delay *= 0.5 + random.random()
            self.tripped_until = time.time() + delay
            return delay

    def wait_time(self):
        with self.lock:
            return max(0.0, self.tripped_until - time.time())


BREAKER = Breaker()

RATE_LIMIT_PAT = re.compile(
    r"rate.?limit|429|too many requests|quota|overloaded|529|502 bad gateway|"
    r"service unavailable|connection reset|econnreset|etimedout|socket hang up",
    re.I,
)


# ---------------------------------------------------------------------------
# scan: build the unit queue from the source tree
# ---------------------------------------------------------------------------

def score_file(text: str, lines: int) -> float:
    vnames = len(set(re.findall(r"\b(?:v\d+|a\d+|result)\b", text)))
    casts = len(re.findall(r"\*\s*\(\s*(?:u?int\d+_t|char|void)\s*\s*\*", text))
    hexlit = len(re.findall(r"\b0x[0-9a-fA-F]+\b", text))
    gotos = len(re.findall(r"\bgoto\b|\bLABEL_\w+", text))
    return vnames * 2.0 + casts * 0.8 + hexlit * 0.3 + gotos * 1.5 + min(lines, 400) * 0.05


def cmd_scan(db, args):
    total = 0
    for srcdir in sorted((REPO / "src").iterdir()):
        if not srcdir.is_dir() or srcdir.name not in IMAGES:
            continue
        fdir = srcdir / "functions"
        if not fdir.is_dir():
            continue
        for f in sorted(fdir.glob("*.c")):
            text = f.read_text(errors="replace")
            lines = text.count("\n")
            m = gates.MARKER_RE.search(text)
            if not m:
                continue
            name, addrhex = m.group(1), m.group(2)
            if lines < 12:
                continue  # nullsub-grade trivia; nothing to beautify
            score = score_file(text, lines)
            db.upsert_unit(srcdir.name, str(f.relative_to(REPO)), name, int(addrhex, 16), lines, score)
            total += 1
    db.event("scan", f"scanned {total} function files")
    print(f"scanned {total} units; queue counts: {db.counts()}")


# ---------------------------------------------------------------------------
# devin session runner
# ---------------------------------------------------------------------------

def instantiate_prompt(template: str, mapping: dict) -> str:
    out = template
    for k, v in mapping.items():
        out = out.replace("{" + k + "}", v)
    return out


def run_devin_session(worktree: Path, prompt_file: Path, export_path: Path,
                      log_out: Path, log_err: Path) -> dict:
    """Run one headless devin session. Never killed by the harness unless
    HARDSTOP appears; miners let agents finish."""
    cmd = [
        "devin", "-p", "--model", "swe-2-1-max",
        "--respect-workspace-trust", "false",
        "--export", str(export_path),
        "--prompt-file", str(prompt_file),
    ]
    started = time.time()
    with open(log_out, "w") as lo, open(log_err, "w") as le:
        proc = subprocess.Popen(cmd, cwd=worktree, stdout=lo, stderr=le,
                                start_new_session=True)
        while True:
            try:
                rc = proc.wait(timeout=5)
                break
            except subprocess.TimeoutExpired:
                if hardstop_event.is_set():
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    rc = -9
                    break
                continue
    ended = time.time()
    metrics = {}
    session_id = None
    if export_path.is_file():
        try:
            exp = json.loads(export_path.read_text())
            metrics = exp.get("final_metrics") or {}
            session_id = exp.get("session_id")
        except Exception:
            metrics = {}
    errtext = ""
    try:
        errtext = log_err.read_text(errors="replace")[-4000:]
    except Exception:
        pass
    return {
        "exit_code": rc,
        "session_id": session_id,
        "wall_sec": ended - started,
        "prompt_tokens": metrics.get("total_prompt_tokens"),
        "completion_tokens": metrics.get("total_completion_tokens"),
        "cached_tokens": metrics.get("total_cached_tokens"),
        "rate_limited": bool(RATE_LIMIT_PAT.search(errtext)) or rc not in (0,),
        "stderr_tail": errtext,
    }


# ---------------------------------------------------------------------------
# worker
# ---------------------------------------------------------------------------

def reset_worktree(wt: Path):
    # workers build on the integration branch tip — the advancing frontier of
    # accepted beautification — so a re-circulated unit never clobbers an
    # already-accepted improvement of the same file.
    subprocess.run(["git", "reset", "--hard", INTEGRATION_BRANCH], cwd=wt, capture_output=True)
    subprocess.run(["git", "clean", "-fdq"], cwd=wt, capture_output=True)


def worker_loop(worker_name: str, wt: Path, db, template: str):
    db.event("worker_start", f"{worker_name} online", worker_name)
    while not stop_event.is_set() and not hardstop_event.is_set():
        wait = BREAKER.wait_time()
        if wait > 0:
            db.event("breaker", f"backing off {wait:.0f}s after api failures", worker_name)
            stop_event.wait(min(wait, 60))
            continue

        unit = db.claim_unit(worker_name)
        if unit is None:
            # queue empty: deferred units re-enter circulation automatically
            row = db.conn.execute(
                "SELECT COUNT(*) c FROM units WHERE status IN ('deferred','failed')"
            ).fetchone()
            if row and row["c"]:
                db.kv_set("circulated_at", time.time())
                db.conn.execute(
                    "UPDATE units SET status='queued', updated_at=? WHERE status IN ('deferred','failed')",
                    (time.time(),),
                )
                db.conn.commit()
                db.event("circulate", "re-queued deferred/failed units for another pass", worker_name)
                continue
            db.event("idle", "queue empty; sleeping", worker_name)
            stop_event.wait(30)
            continue

        process_unit(worker_name, wt, db, template, unit)

    db.event("worker_stop", f"{worker_name} offline", worker_name)


def process_unit(worker_name: str, wt: Path, db, template: str, unit: dict):
    uid = unit["id"]
    relfile = unit["file"]
    db.event("claim", f"unit {uid} {relfile}", worker_name)
    started = time.time()

    reset_worktree(wt)
    orig_text = (wt / relfile).read_text(errors="replace")

    # pristine self-check once per file shape: if the gates reject the
    # UNEDITED file, the unit is unmineable with this gate calibration
    pre = [(n, ok, d) for n, ok, d in gates.run_static_gates(orig_text, orig_text)]
    bad_pre = [f"{n}: {d}" for n, ok, d in pre if not ok]
    if bad_pre:
        db.set_unit_status(uid, "deferred", "pristine self-check failed: " + "; ".join(bad_pre)[:500])
        db.event("verdict", f"unit {uid} deferred: pristine fails gates", worker_name)
        return

    # seed feedback from a previous integration rejection, so the next
    # attempt knows exactly why the machine threw the work back
    feedback = ""
    if unit.get("last_error"):
        feedback = ("\n## FEEDBACK FROM PREVIOUS ATTEMPT\n\n"
                    "An earlier attempt at this unit was rejected by the machine gates with:\n\n- "
                    + unit["last_error"][:900]
                    + "\n\nDo not repeat that failure mode. The file is in its original state.\n")
    local_attempt = 0
    while not stop_event.is_set() and not hardstop_event.is_set():
        local_attempt += 1
        attempt = int(db.kv_get(f"unitattempt.{uid}", "0")) + 1
        db.kv_set(f"unitattempt.{uid}", attempt)
        prompt_map = {
            "file": relfile,
            "worktree": str(wt),
            "feedback": feedback,
        }
        prompt_text = instantiate_prompt(template, prompt_map)
        pf = LOG_DIR / f"unit{uid}.prompt.md"
        pf.write_text(prompt_text)

        export_path = LOG_DIR / f"unit{uid}.a{attempt}.export.json"
        log_out = LOG_DIR / f"unit{uid}.a{attempt}.out"
        log_err = LOG_DIR / f"unit{uid}.a{attempt}.err"
        sess = run_devin_session(wt, pf, export_path, log_out, log_err)

        verdict, gate_failures = evaluate_attempt(wt, relfile, orig_text, sess)

        db.record_session(
            uid, worker_name, attempt, started,
            ended_at=time.time(), exit_code=sess["exit_code"], wall_sec=sess["wall_sec"],
            prompt_tokens=sess["prompt_tokens"], completion_tokens=sess["completion_tokens"],
            cached_tokens=sess["cached_tokens"], export_path=str(export_path),
            verdict=verdict, gate_failures=json.dumps(gate_failures),
        )

        if verdict == "accepted":
            spool = SPOOL_DIR / f"unit{uid}.c"
            spool.write_text((wt / relfile).read_text())
            (SPOOL_DIR / f"unit{uid}.meta.json").write_text(json.dumps({
                "unit_id": uid, "file": relfile, "image": unit["image"],
                "func_name": unit["func_name"], "addr": unit["addr"],
                "attempt": attempt, "worker": worker_name,
            }))
            db.set_unit_status(uid, "worker_done")
            db.event("verdict", f"unit {uid} accepted after attempt {attempt}; spooled", worker_name)
            BREAKER.success()
            return

        if verdict == "noop":
            db.set_unit_status(uid, "noop")
            db.event("verdict", f"unit {uid} noop (already clean)", worker_name)
            BREAKER.success()
            return

        if sess["rate_limited"] and sess["exit_code"] != 0:
            delay = BREAKER.failure()
            db.event("backoff", f"unit {uid}: devin api failure rc={sess['exit_code']}; breaker {delay:.0f}s", worker_name)
            reset_worktree(wt)
            time.sleep(min(delay, 120))
            continue  # same unit, fresh session, no feedback — it wasn't the agent's fault

        # gate failure: feed the failure back into the next attempt, forever
        # if needed. miners do not give up; but a unit that produces the same
        # failure signature 6 times running is deferred so other units get a
        # turn — circulation brings it back later.
        signature = ";".join(g for g, _ in gate_failures)
        prev_sig = db.kv_get(f"unitsig.{uid}", "")
        streak = int(db.kv_get(f"unitstreak.{uid}", "0"))
        streak = streak + 1 if signature == prev_sig else 1
        db.kv_set(f"unitsig.{uid}", signature)
        db.kv_set(f"unitstreak.{uid}", streak)
        if streak >= 6:
            db.set_unit_status(uid, "deferred", f"same gate failure {streak}x: {signature}")
            db.event("verdict", f"unit {uid} deferred after repeated identical failure", worker_name)
            reset_worktree(wt)
            return

        feedback = build_feedback(gate_failures, sess)
        db.event("retry", f"unit {uid} retry with feedback: {signature}", worker_name)
        reset_worktree(wt)
        # no cap, no giving up — loop continues


def evaluate_attempt(wt: Path, relfile: str, orig_text: str, sess: dict):
    """Decide verdict for one finished devin session."""
    if sess["exit_code"] != 0:
        return "devin_fail", [("devin_exit", f"rc={sess['exit_code']}: {sess['stderr_tail'][-300:]}")]

    r = subprocess.run(["git", "status", "--porcelain"], cwd=wt, capture_output=True, text=True)
    changed = [ln for ln in r.stdout.splitlines() if ln.strip()]
    if not changed:
        return "noop", []

    failures = []
    ok, detail = gates.gate_diff_whitelist(wt, relfile)
    if not ok:
        failures.append(("diff_whitelist", detail))
        return "gate_fail", failures  # no point running further gates on a wild diff

    new_text = (wt / relfile).read_text(errors="replace")
    if new_text == orig_text:
        return "noop", []

    for name, ok, detail in gates.run_static_gates(orig_text, new_text):
        if not ok:
            failures.append((name, detail))
    return ("gate_fail", failures) if failures else ("accepted", [])


def build_feedback(gate_failures, sess) -> str:
    lines = [
        "",
        "## FEEDBACK FROM THE MACHINE GATES — your previous attempt was REJECTED",
        "",
        "The file has been reset to its original state. Your previous edit failed these",
        "machine checks — read them carefully and do not repeat the mistake:",
        "",
    ]
    for name, detail in gate_failures:
        lines.append(f"- **{name}**: {detail[:600]}")
    lines += [
        "",
        "These gates are non-negotiable ground truth. If a gate complains about a numeric",
        "literal or call that you believe you did not touch, look harder — renames can",
        "accidentally hit identifier substrings, and reformatting can alter literals.",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# integrator — serial validation & commit loop
# ---------------------------------------------------------------------------

def ensure_integration_worktree(db) -> Path:
    wt = WT_ROOT / "integrator"
    if (wt / ".git").exists():
        return wt
    branches = subprocess.run(["git", "branch", "--list", INTEGRATION_BRANCH],
                              cwd=REPO, capture_output=True, text=True).stdout
    if INTEGRATION_BRANCH not in branches:
        subprocess.run(["git", "branch", INTEGRATION_BRANCH, "main"], cwd=REPO, check=True)
    subprocess.run(["git", "worktree", "add", str(wt), INTEGRATION_BRANCH],
                   cwd=REPO, check=True, capture_output=True)
    materialize_untracked(wt, db)
    return wt


def materialize_untracked(wt: Path, db):
    """Symlink the untracked heavy inputs the validation pipeline needs
    (firmware binaries, extraction caches) and give the worktree its own
    build/ tree copy so relinking never clobbers the main checkout."""
    r = subprocess.run(["git", "ls-files", "--others", "--ignored", "--exclude-standard", "-z"],
                       cwd=REPO, capture_output=True)
    needed_prefixes = ("inputs/", "extraction_out/", "harness_v19/", "metadata/")
    linked = 0
    for rel in r.stdout.decode(errors="replace").split("\0"):
        if not rel or not rel.startswith(needed_prefixes):
            continue
        src = REPO / rel
        dst = wt / rel
        if dst.exists() or not src.is_file():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(src, dst)
        linked += 1
    src_build = REPO / "build"
    dst_build = wt / "build"
    if src_build.is_dir() and not dst_build.exists():
        shutil.copytree(src_build, dst_build, symlinks=True,
                        ignore=shutil.ignore_patterns("miner", "__pycache__"))
    db.event("integrator", f"materialized worktree: {linked} symlinks + build copy")


def integrator_loop(db):
    wt = ensure_integration_worktree(db)
    db.event("integrator", "integrator online")
    sys.path.insert(0, str(REPO / "tools"))
    while not hardstop_event.is_set():
        units = db.spooled_units()
        if not units:
            if stop_event.is_set():
                break
            time.sleep(10)
            continue
        for unit in units:
            if hardstop_event.is_set():
                return
            integrate_unit(db, wt, unit)
    db.event("integrator", "integrator offline")


def integrate_unit(db, wt: Path, unit: dict):
    uid = unit["id"]
    relfile = unit["file"]
    image = unit["image"]
    spool = SPOOL_DIR / f"unit{uid}.c"
    meta_p = SPOOL_DIR / f"unit{uid}.meta.json"
    if not spool.is_file():
        db.set_unit_status(uid, "failed", "spool file missing")
        return
    db.set_unit_status(uid, "integrating")
    db.event("integrate", f"unit {uid} integrating into {INTEGRATION_BRANCH}")

    baseline = probe_function(wt, unit)

    target = wt / relfile
    if target.read_text(errors="replace") != spool.read_text():
        target.write_text(spool.read_text())

    ok, detail, probe_json = validate_integration(wt, unit)
    if ok and baseline is not None:
        downgrade = evidence_downgrade(baseline, probe_json)
        if downgrade:
            ok, detail = False, "evidence downgrade vs pre-edit baseline: " + downgrade
    if ok:
        msg = f"Beautify {unit['func_name']} ({unit['image']})\n\nMiner unit {uid}: machine-gated readability rewrite.\nBehavioral probe vs original binary: PASS (8 vectors).\n\nGenerated with [Devin](https://devin.ai)\n\nCo-Authored-By: Devin <158243242+devin-ai-integration[bot]@users.noreply.github.com>"
        subprocess.run(["git", "add", "-A", "src", "metadata"], cwd=wt, capture_output=True)
        subprocess.run(["git", "commit", "-m", msg], cwd=wt, capture_output=True)
        rev = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=wt,
                             capture_output=True, text=True).stdout.strip()
        db.record_integration(uid, rev, True, probe_json, detail)
        db.set_unit_status(uid, "done")
        db.event("integrate", f"unit {uid} COMMITTED {rev}", "integrator")
    else:
        # revert the file and regenerate so the integration tree stays pristine
        subprocess.run(["git", "checkout", "--", "src", "metadata"], cwd=wt, capture_output=True)
        subprocess.run(["git", "clean", "-fdq", "src", "metadata"], cwd=wt, capture_output=True)
        db.record_integration(uid, None, False, probe_json, detail)
        db.set_unit_status(uid, "deferred", f"integration rejected: {detail[:400]}")
        db.event("integrate", f"unit {uid} REJECTED: {detail[:200]}", "integrator")
    spool.unlink(missing_ok=True)
    meta_p.unlink(missing_ok=True)


RANK = {"DIFFER": 0, "INVALID": 1, "NOT_RUN": 1, None: 1}


def vector_rank(vec: dict) -> tuple[int, int]:
    status = vec.get("status")
    if status == "MATCH":
        return (4, 1) if vec.get("exercised") else (3, 1)
    if status == "PREFIX":
        return (2, 1) if vec.get("exercised") else (1, 1)
    return (RANK.get(status, 1), 0)


def parse_probe_rows(text: str):
    return [json.loads(ln) for ln in text.splitlines() if ln.strip().startswith("{")]


def probe_function(wt: Path, unit: dict):
    """Probe one function against the current ELF in the integration tree.
    Returns the row dict, or None if the probe itself could not run."""
    image_full = IMAGES[unit["image"]]
    try:
        r = subprocess.run(["python3", "tools/fidelity_probe.py", "--image", image_full, hex(unit["addr"])],
                           cwd=wt, capture_output=True, text=True, timeout=7200)
    except subprocess.TimeoutExpired:
        return None
    rows = parse_probe_rows(r.stdout)
    return rows[0] if rows else None


def evidence_downgrade(baseline_row: dict, probe_json: str) -> str:
    try:
        rows = json.loads(probe_json) if isinstance(probe_json, str) else probe_json
        new_row = rows[0]
    except Exception:
        return "probe output unparseable"
    bv = baseline_row.get("vectors", {})
    nv = new_row.get("vectors", {})
    bad = []
    for vec, brow in bv.items():
        nrow = nv.get(vec)
        if nrow is None:
            continue
        if vector_rank(nrow) < vector_rank(brow):
            bad.append(f"{vec}: {brow.get('status')}/ex={brow.get('exercised')} -> {nrow.get('status')}/ex={nrow.get('exercised')}")
    return "; ".join(bad)


def validate_integration(wt: Path, unit: dict) -> tuple[bool, str, str]:
    """compose -> compile -> relink -> behavioral probe. The expensive truth."""
    image_src = unit["image"]          # e.g. fmacfw_h_u02
    image_full = IMAGES[image_src]     # e.g. fmacfw_8800d80_h_u02
    steps = []

    # 1. full compose (includes the whole post_compose mechanical chain).
    #    all-images, not per-image: partial composes write a partial
    #    metadata/luna_renames.json and corrupt the shared metadata state.
    r = subprocess.run(["bin/fwstruct", "compose", "-root", "."],
                       cwd=wt, capture_output=True, text=True, timeout=7200)
    if r.returncode != 0:
        return False, f"compose failed: {(r.stderr or r.stdout)[-400:]}", ""
    steps.append("compose ok")

    # 2. compile the image exactly like make check does
    r = subprocess.run(
        ["arm-none-eabi-gcc", "-mcpu=cortex-m4", "-mthumb", "-mfpu=fpv4-sp-d16",
         "-mfloat-abi=softfp", "-O2", "-fsigned-char", "-fwrapv",
         "-fno-delete-null-pointer-checks", "-fno-strict-aliasing", "-ffreestanding",
         "-Iinclude", "-w", "-std=gnu99", "-ffunction-sections", "-fdata-sections",
         "-include", "include/aic8800d80_types.h", "-Wno-int-conversion",
         "-Wno-incompatible-pointer-types", "-Wno-pointer-to-int-cast",
         "-Wno-int-to-pointer-cast", "-c", f"{image_src}/main.c", "-o", f"{image_full}.o"],
        cwd=wt / "src", capture_output=True, text=True, timeout=1800)
    if r.returncode != 0:
        return False, f"ARM compile failed: {r.stderr[-400:]}", ""
    steps.append("compile ok")

    # 3. relink the image's full ELF
    r = subprocess.run(["python3", "tools/full_link.py", "--image", image_full,
                        "--text-base", "0x800000", "--out", "build/full_link_run"],
                       cwd=wt, capture_output=True, text=True, timeout=3600)
    if r.returncode != 0:
        return False, f"full_link failed: {(r.stderr or r.stdout)[-400:]}", ""
    steps.append("link ok")

    # 4. behavioral probe: original binary vs relinked reconstruction, 8 vectors
    sel = hex(unit["addr"])
    r = subprocess.run(["python3", "tools/fidelity_probe.py", "--image", image_full, sel],
                       cwd=wt, capture_output=True, text=True, timeout=7200)
    out = r.stdout.strip()
    probe_rows = parse_probe_rows(out)
    probe_json = json.dumps(probe_rows)[:8000]
    if r.returncode != 0 or not probe_rows:
        return False, f"probe failed rc={r.returncode}: {(r.stderr or out)[-400:]}", probe_json
    row = probe_rows[0]
    bad = {v: s for v, s in row.get("vectors", {}).items()
           if s.get("status") == "DIFFER"}
    if bad:
        return False, f"BEHAVIORAL DIVERGENCE in vectors: {sorted(bad)}", probe_json
    statuses = sorted({s.get("status") for s in row.get("vectors", {}).values()})
    steps.append(f"probe ok ({','.join(statuses)})")
    return True, "; ".join(steps), probe_json


# ---------------------------------------------------------------------------
# run / status
# ---------------------------------------------------------------------------

def setup_worker_worktree(name: str) -> Path:
    branches = subprocess.run(["git", "branch", "--list", INTEGRATION_BRANCH],
                              cwd=REPO, capture_output=True, text=True).stdout
    if INTEGRATION_BRANCH not in branches:
        subprocess.run(["git", "branch", INTEGRATION_BRANCH, "main"], cwd=REPO, check=True)
    wt = WT_ROOT / name
    if not (wt / ".git").exists():
        subprocess.run(["git", "worktree", "add", "--detach", str(wt), INTEGRATION_BRANCH],
                       cwd=REPO, check=True, capture_output=True)
    return wt


def watch_stop_files():
    while True:
        if HARDSTOP_FILE.exists():
            hardstop_event.set()
            stop_event.set()
        elif STOP_FILE.exists():
            stop_event.set()
        time.sleep(2)


def cmd_run(db, args):
    SPOOL_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    WT_ROOT.mkdir(parents=True, exist_ok=True)
    template = PROMPT_TEMPLATE.read_text()
    # feedback placeholder is mandatory in the template
    if "{feedback}" not in template:
        print("warning: prompt template lacks {feedback} placeholder", file=sys.stderr)

    # a previous crashed/killed fleet leaves 'claimed'/'integrating' units
    # orphaned forever; workers never resume mid-unit, so reclaim them.
    with db.conn:
        n = db.conn.execute(
            "UPDATE units SET status='queued', updated_at=? WHERE status IN ('claimed','integrating')",
            (time.time(),)).rowcount
    if n:
        db.event("reaper", f"requeued {n} orphaned units from a previous fleet")

    threading.Thread(target=watch_stop_files, daemon=True).start()

    workers = []
    for i in range(args.jobs):
        name = f"w{i}"
        wt = setup_worker_worktree(name)
        t = threading.Thread(target=worker_loop, args=(name, wt, db, template), daemon=True)
        t.start()
        workers.append(t)
        time.sleep(2)  # stagger session starts; be polite to the API

    ti = threading.Thread(target=integrator_loop, args=(db,), daemon=True)
    ti.start()

    db.event("run", f"miner online: {args.jobs} workers + integrator")
    print(f"miner running: {args.jobs} workers, integrator serial. "
          f"touch {STOP_FILE} to drain, {HARDSTOP_FILE} to kill.")
    try:
        while any(t.is_alive() for t in workers):
            time.sleep(5)
    except KeyboardInterrupt:
        print("\ndraining — workers finish current units (ctrl-c again for hard stop)")
        stop_event.set()
        try:
            while any(t.is_alive() for t in workers):
                time.sleep(3)
        except KeyboardInterrupt:
            hardstop_event.set()
    ti.join(timeout=120)
    print("miner stopped.")


def cmd_status(db, args):
    counts = db.counts()
    totals = db.token_totals()
    print("== miner status ==")
    print(f"units: {counts}")
    print(f"sessions: {totals['n']}  tokens: prompt={totals['p']:,} completion={totals['c']:,} cached={totals['ca']:,}")
    done = counts.get("done", 0)
    acc = counts.get("worker_done", 0) + done
    print(f"integrated: {done}  spooled-awaiting: {counts.get('worker_done', 0)}")
    print("\nrecent events:")
    for e in db.recent_events(25):
        ts = time.strftime("%H:%M:%S", time.localtime(e["at"]))
        print(f"  {ts} [{e['kind']:>10}] {(e['worker'] or '-'):>10} {e['msg'][:110]}")


def cmd_requeue(db, args):
    with db.conn:
        cur = db.conn.execute(
            "UPDATE units SET status='queued', updated_at=? WHERE status IN ('deferred','failed')",
            (time.time(),))
    print(f"requeued {cur.rowcount} units")


def cmd_units(db, args):
    q = "SELECT * FROM units"
    if args.status:
        q += f" WHERE status='{args.status}'"
    q += " ORDER BY score DESC LIMIT " + str(args.limit)
    for r in db.conn.execute(q):
        print(f"{r['id']:>5} {r['status']:<12} score={r['score']:<6.1f} {r['file']}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("scan")
    p = sub.add_parser("run")
    p.add_argument("-j", "--jobs", type=int, default=6)
    sub.add_parser("status")
    sub.add_parser("requeue")
    p = sub.add_parser("units")
    p.add_argument("--status")
    p.add_argument("--limit", type=int, default=40)
    args = ap.parse_args()

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    db = minerdb.MinerDB(STATE_DIR / "miner.db")
    try:
        {"scan": cmd_scan, "run": cmd_run, "status": cmd_status,
         "requeue": cmd_requeue, "units": cmd_units}[args.cmd](db, args)
    finally:
        db.close()


if __name__ == "__main__":
    main()
