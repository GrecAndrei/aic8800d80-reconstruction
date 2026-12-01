#!/usr/bin/env python3
"""gates.py — fast static anti-gaming gates for miner units.

These gates are deliberately strict in the direction of safety: they treat the
original decompiled text as ground truth and reject any edit whose static
footprint cannot be a pure readability improvement. Behavioral equivalence is
proven separately by the integration-time execution probe; these gates exist
to cheaply reject bad edits before paying for a relink+probe, and to catch
semantic damage in areas the probe cannot reach (nonreturning functions,
unprobed inputs).

Every gate returns (ok, detail). The harness also runs all gates against the
PRISTINE original as a self-check: a gate that fails on the unmodified file is
broken, not the edit.
"""
import re
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

MACRO_BLOCK_RE = re.compile(r"^#define\s+(LOBYTE|HIBYTE|LOWORD|HIWORD|LODWORD|HIDWORD|BYTE\d|WORD\d|DWORD|BY\b)\b[^\n]*\n", re.M)
COMMENT_RE = re.compile(r"//[^\n]*|/\*.*?\*/", re.S)
NUMLIT_RE = re.compile(r"\b0[xX][0-9a-fA-F]+[uUlL]*\b|\b\d+[uUlL]+\b|\b\d+\b")
STRING_RE = re.compile(r'"(?:\\.|[^"\\\n])*"')
CALL_RE = re.compile(r"\b([A-Za-z_]\w*)\s*\(")
MARKER_RE = re.compile(r"^// (\w+) @ 0x([0-9a-fA-F]+)[^\n]*$", re.M)

CONTROL_WORDS = {"if", "for", "while", "switch", "return", "sizeof", "do", "else", "case"}


def strip_comments(text: str) -> str:
    return COMMENT_RE.sub(" ", text)


def split_file(text: str):
    """Split a function file into (header_block, marker_line, signature, body).

    header_block: everything before the marker line (includes, macros, externs)
    signature: text from end of marker line to the first '{' (exclusive)
    body: from '{' to EOF
    Returns None parts if the shape is unrecognizable.
    """
    m = MARKER_RE.search(text)
    if not m:
        return None, None, None, None
    header = text[: m.start()]
    marker = m.group(0)
    brace = text.find("{", m.end())
    if brace < 0:
        return header, marker, None, None
    sig = text[m.end():brace]
    body = text[brace:]
    return header, marker, sig, body


def numlit_multiset(text: str) -> Counter:
    text = strip_comments(text)
    text = STRING_RE.sub('""', text)
    out = Counter()
    for tok in NUMLIT_RE.findall(text):
        t = tok.lower().rstrip("ul")
        if tok.lower().startswith("0x"):
            t = hex(int(tok.rstrip("uUlL"), 16))
        else:
            t = str(int(tok.rstrip("uUlL"), 10))
        out[t] += 1
    return out


def string_multiset(text: str) -> Counter:
    return Counter(STRING_RE.findall(strip_comments(text)))


def call_multiset(text: str) -> Counter:
    text = STRING_RE.sub('""', strip_comments(text))
    c = Counter(CALL_RE.findall(text))
    for w in CONTROL_WORDS:
        c.pop(w, None)
    return c


def norm_sig(sig: str) -> tuple[str, str, list[str]] | None:
    """Normalize a signature to (return_type, name, [param types]) modulo param names."""
    s = strip_comments(sig)
    s = re.sub(r"\s+", " ", s).strip().rstrip("{").strip()
    m = re.match(r"^(?P<ret>.+?)\s+(?P<name>\w+)\s*\((?P<params>.*)\)\s*$", s)
    if not m:
        return None
    params = m.group("params").strip()
    types = []
    if params and params != "void":
        for p in split_params(params):
            p = p.strip()
            # drop the trailing parameter name: last identifier not preceded by * or type keyword
            pm = re.match(r"^(?P<type>.*?)(?P<name>\w+)$", p)
            if not pm:
                return None
            t = pm.group("type")
            t = re.sub(r"\s+", " ", t).strip()
            t = t.replace(" *", "*").replace("* ", "*")
            types.append(t)
    ret = re.sub(r"\s+", " ", m.group("ret")).strip()
    return ret, m.group("name"), types


def split_params(params: str) -> list[str]:
    out, depth, cur = [], 0, []
    for ch in params:
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        if ch == "," and depth == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if cur:
        out.append("".join(cur))
    return out


def gate_diff_whitelist(worktree: Path, relfile: str) -> tuple[bool, str]:
    """Only the target file may be modified; nothing created or deleted."""
    r = subprocess.run(["git", "status", "--porcelain"], cwd=worktree, capture_output=True, text=True)
    lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
    bad = []
    for ln in lines:
        path = ln[3:].strip()
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        if path != relfile:
            bad.append(f"{ln[:2]} {path}")
    if bad:
        return False, "unexpected changes: " + "; ".join(bad[:8])
    if not lines:
        return False, "no changes at all"
    return True, "only target file changed"


def gate_header_frozen(orig: str, new: str) -> tuple[bool, str]:
    oh, om, _, _ = split_file(orig)
    nh, nm, _, _ = split_file(new)
    if om is None or nm is None:
        return False, "marker line missing or malformed"
    if om != nm:
        return False, f"marker line changed: {om!r} -> {nm!r}"
    if (oh or "") != (nh or ""):
        return False, "include/macro/extern header block changed"
    return True, "header and marker frozen"


def gate_signature(orig: str, new: str) -> tuple[bool, str]:
    _, _, osig, _ = split_file(orig)
    _, _, nsig, _ = split_file(new)
    if osig is None or nsig is None:
        return False, "signature region unparseable"
    o = norm_sig(osig)
    n = norm_sig(nsig)
    if o is None or n is None:
        # fall back to strict comparison — the safe direction
        if re.sub(r"\s+", "", strip_comments(osig)) == re.sub(r"\s+", "", strip_comments(nsig)):
            return True, "signature byte-equivalent (unparsed fallback)"
        return False, "signature unparseable and textually different"
    if o[0] != n[0]:
        return False, f"return type changed: {o[0]!r} -> {n[0]!r}"
    if o[1] != n[1]:
        return False, f"function renamed: {o[1]!r} -> {n[1]!r}"
    if o[2] != n[2]:
        return False, f"parameter types changed: {o[2]} -> {n[2]}"
    return True, "signature frozen modulo parameter names"


def gate_literals(orig: str, new: str) -> tuple[bool, str]:
    _, _, _, obody = split_file(orig)
    _, _, _, nbody = split_file(new)
    if obody is None or nbody is None:
        return False, "body unparseable"
    o, n = numlit_multiset(obody), numlit_multiset(nbody)
    if o != n:
        missing = o - n
        added = n - o
        return False, f"numeric literal drift: missing={dict(list(missing.items())[:6])} added={dict(list(added.items())[:6])}"
    os_, ns_ = string_multiset(obody), string_multiset(nbody)
    if os_ != ns_:
        return False, "string literal drift"
    return True, "literals preserved"


def gate_call_surface(orig: str, new: str) -> tuple[bool, str]:
    _, _, _, obody = split_file(orig)
    _, _, _, nbody = split_file(new)
    if obody is None or nbody is None:
        return False, "body unparseable"
    o, n = call_multiset(obody), call_multiset(nbody)
    if o != n:
        missing = o - n
        added = n - o
        return False, f"call/macro surface drift: missing={dict(missing)} added={dict(added)}"
    return True, "call surface preserved"


def gate_no_new_includes(new: str) -> tuple[bool, str]:
    # the header block is frozen by another gate; this is defense in depth vs
    # preprocessor tricks injected in the body
    _, _, sig, body = split_file(new)
    region = (sig or "") + (body or "")
    if re.search(r"^\s*#\s*(include|define|undef|if|ifdef|pragma)", region, re.M):
        return False, "preprocessor directive inside function signature/body"
    return True, "no preprocessor injection"


def gate_size_sanity(orig: str, new: str) -> tuple[bool, str]:
    if len(new) < len(orig) * 0.25:
        return False, f"body shrank to {len(new)}/{len(orig)} bytes — likely truncation"
    if len(new) > len(orig) * 4 + 4000:
        return False, "body ballooned >4x — likely padding/duplication"
    return True, "size sane"


FAST_GATES = [
    ("header_frozen", gate_header_frozen),
    ("signature", gate_signature),
    ("literals", gate_literals),
    ("call_surface", gate_call_surface),
    ("no_preproc", lambda o, n: gate_no_new_includes(n)),
    ("size_sanity", gate_size_sanity),
]


def run_static_gates(orig: str, new: str) -> list[tuple[str, bool, str]]:
    out = []
    for name, fn in FAST_GATES:
        try:
            ok, detail = fn(orig, new)
        except Exception as e:  # a broken gate never passes an edit
            ok, detail = False, f"gate error: {e}"
        out.append((name, ok, detail))
    return out


def gate_syntax_compile(worktree: Path, relfile: str) -> tuple[bool, str]:
    """Syntax-check the edited file with the REAL build's macro environment.

    The per-file `#define LOWORD...` block uses rvalue-only Hex-Rays macros
    while the composed build uses the lvalue-capable versions from
    aic8800d80_types.h; the block is stripped here so the check reflects the
    real build.
    """
    src = (worktree / relfile).read_text()
    stripped = MACRO_BLOCK_RE.sub("", src)
    with tempfile.NamedTemporaryFile("w", suffix=".c", delete=False) as tf:
        tf.write(stripped)
        tmp = tf.name
    try:
        r = subprocess.run(
            ["arm-none-eabi-gcc", "-mcpu=cortex-m4", "-mthumb", "-mfpu=fpv4-sp-d16",
             "-mfloat-abi=softfp", "-fsigned-char", "-fwrapv",
             "-fno-delete-null-pointer-checks", "-fno-strict-aliasing", "-ffreestanding",
             "-I", str(worktree / "src/include"), "-w", "-std=gnu99",
             "-include", str(worktree / "src/include/aic8800d80_types.h"),
             "-fsyntax-only", tmp],
            capture_output=True, text=True, timeout=120,
        )
        if r.returncode != 0:
            err = "\n".join(r.stderr.splitlines()[:12])
            return False, f"syntax compile failed:\n{err}"
        return True, "syntax compiles in build macro environment"
    except subprocess.TimeoutExpired:
        return False, "syntax compile timed out"
    finally:
        Path(tmp).unlink(missing_ok=True)


def pristine_selfcheck(orig: str, worktree: Path, relfile: str) -> list[tuple[str, bool, str]]:
    """Run every gate against the UNMODIFIED original. Any failure means the
    gate itself is mis-calibrated for this file — the harness must treat the
    unit as unmineable rather than rejecting real edits."""
    results = run_static_gates(orig, orig)
    ok, detail = gate_syntax_compile(worktree, relfile)
    results.append(("syntax", ok, detail))
    return results
