#!/usr/bin/env python3
"""
chatgpt_patch_to_git.py — Converteer ChatGPT-achtige patches én gewone unified diffs
naar (1) git-compatibele unified patch (-p), (2) git --raw regels.

Gebruik:
  python chatgpt_patch_to_git.py -i INPUT.diff -r /pad/naar/repo -o out.patch --format patch
  python chatgpt_patch_to_git.py -i INPUT.diff -r . --format raw
  python chatgpt_patch_to_git.py -i INPUT.diff --format both -o out.patch

Opties:
  -i/--input    : verplicht, pad naar patch/diff
  -r/--repo-root: repo root (default .)
  -o/--output   : (alleen voor patch/both) unified patch output-bestand
  --format      : patch | raw | both (default: patch)
  --crlf        : normaliseer CRLF->LF voor diff-berekening
  --no-index    : sla 'index …' headers over in patch
"""

from __future__ import annotations
import argparse, os, re, sys, stat, hashlib, difflib
from pathlib import Path
from typing import Dict, List, Tuple

# ==== Logging ====
def log(msg: str): print(f"[chatgpt2git] {msg}", file=sys.stderr)

# ==== Helpers ====
def read_text(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""

def normalize_lines(s: str, force_unix: bool) -> List[str]:
    if force_unix: s = s.replace("\r\n", "\n")
    return s.splitlines(keepends=False)

def file_mode_str(p: Path) -> str:
    try:
        st = p.stat()
        is_exec = bool(st.st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH))
        return "100755" if is_exec else "100644"
    except FileNotFoundError:
        return "100644"

def fake_index_hash(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:7]

def git_blob_sha1(lines: List[str]) -> str:
    data = ("\n".join(lines)).encode("utf-8")
    header = f"blob {len(data)}\0".encode("utf-8")
    return hashlib.sha1(header + data).hexdigest()

def unprefix(line: str) -> tuple[str, str]:
    if line.startswith("+"): return ("ADD", line[1:])
    if line.startswith("-"): return ("DEL", line[1:])
    return ("CTX", line)

# ==== Extract target content from “hunk-like” bodies ====
def extract_target_from_hunkish(lines: List[str]) -> List[str]:
    """
    Interpreteer hunk-achtige content (regels met ' ', '+', '-') als de
    DOEL-versie van het bestand:
      + en ' ' komen in de output; - wordt weggelaten.
    '@@' regels worden genegeerd (scheiding/hunk headers).
    """
    out: List[str] = []
    for ln in lines:
        if ln.strip().startswith("@@"):
            continue
        op, body = unprefix(ln)
        if op in ("CTX", "ADD"):
            out.append(body)
    return out

# ==== PARSER 1: ChatGPT *** Begin/End Patch ====
RE_BEGIN = re.compile(r"^\*\*\*\s+Begin Patch\s*$")
RE_END   = re.compile(r"^\*\*\*\s+End Patch\s*$")
RE_HDR   = re.compile(r"^\*\*\*\s+(Update|Add|Delete)\s+File:\s+(.+?)\s*$", re.I)

def parse_chatgpt_blocks(text: str) -> List[Tuple[str, str, List[str]]]:
    """
    Retourneert lijst van (action, rel_path, content_lines)
    action ∈ {'update','add','delete'}.
    """
    lines = text.splitlines()
    i, blocks = 0, []
    while i < len(lines):
        if not RE_BEGIN.match(lines[i]):
            i += 1; continue
        i += 1
        if i >= len(lines): break
        m = RE_HDR.match(lines[i])
        if not m:
            # Skip tot End
            while i < len(lines) and not RE_END.match(lines[i]): i += 1
            if i < len(lines): i += 1
            continue
        action = m.group(1).lower()
        rel    = m.group(2).strip()
        i += 1
        content: List[str] = []
        while i < len(lines) and not RE_END.match(lines[i]):
            content.append(lines[i]); i += 1
        if i < len(lines): i += 1
        blocks.append((action, rel, content))
    return blocks

# ==== PARSER 2: Unified / git-like patch ====
# Variaties die we ondersteunen:
#   diff --git a/path b/path
#   --- a/path    +++ b/path
#   --- /dev/null (Add)  of  +++ /dev/null (Delete)
RE_DIFF_GIT = re.compile(r"^diff --git a/(.+?) b/(.+?)\s*$")
RE_FROM     = re.compile(r"^---\s+(?P<from>.+?)\s*$")
RE_TO       = re.compile(r"^\+\+\+\s+(?P<to>.+?)\s*$")

def parse_unified_patch(text: str) -> List[Tuple[str, str, List[str], str]]:
    """
    Parse een “gewone” patch/unified diff.
    Retourneert lijst tuples: (mode, rel_path, hunk_lines, source_hint)
      mode: 'new' | 'delete' | 'modify'
      rel_path: b/path (doelpad)
      hunk_lines: alle regels NA de '+++' header (inclusief @@ en +/-/spatie)
      source_hint: a/path of /dev/null (alleen voor debugging/log)
    """
    lines = text.splitlines()
    i, blocks = 0, []

    # We accepteren zowel met als zonder 'diff --git' headers
    while i < len(lines):
        # Zoek een from/to header paar
        # Eventuele "diff --git" negeren, maar bewaar pad als hint
        if RE_DIFF_GIT.match(lines[i]):
            i += 1
            # Niet verplicht direct daaropvolgend, ga door naar FROM/TO
            # (sommige patches hebben extra headers)
            continue

        m_from = RE_FROM.match(lines[i])
        if not m_from:
            i += 1
            continue
        i += 1
        if i >= len(lines): break
        m_to = RE_TO.match(lines[i])
        if not m_to:
            # Geen to-header → geen geldig blok
            continue
        i += 1

        from_path = m_from.group("from").strip()
        to_path   = m_to.group("to").strip()

        # Normaliseer paden: verwacht 'a/...' en 'b/...', of '/dev/null'
        def normp(p: str) -> str:
            if p == "/dev/null": return p
            # strip leading a/ b/ als aanwezig
            if p.startswith("a/") or p.startswith("b/"):
                return p[2:]
            return p

        src = normp(from_path)
        dst = normp(to_path)

        # Verzamel hunk/body tot volgende '--- ' of EOF
        body: List[str] = []
        while i < len(lines):
            if RE_FROM.match(lines[i]):
                break
            if RE_DIFF_GIT.match(lines[i]):
                # Volgend fileblok start
                break
            body.append(lines[i]); i += 1

        # Mode bepalen
        if src == "/dev/null" and dst != "/dev/null":
            mode = "new"
            rel  = dst
        elif dst == "/dev/null" and src != "/dev/null":
            mode = "delete"
            rel  = src
        else:
            mode = "modify"
            rel  = dst if dst != "/dev/null" else src

        blocks.append((mode, rel, body, src))
    return blocks

# ==== Bouw originals/targets/modes ====
def build_from_chatgpt(blocks: List[Tuple[str, str, List[str]]],
                       repo_root: Path, force_unix: bool):
    originals: Dict[str, List[str]] = {}
    targets:   Dict[str, List[str]] = {}
    modes:     Dict[str, str] = {}
    for action, rel, body in blocks:
        rel = rel.strip()
        if rel not in originals:
            originals[rel] = normalize_lines(read_text((repo_root / rel).resolve()), force_unix)
        if action == "delete":
            targets[rel] = []
            modes[rel] = "delete"
        else:
            targets[rel] = extract_target_from_hunkish(body)
            modes[rel] = "new" if action == "add" or not originals[rel] else "modify"
    return originals, targets, modes

def build_from_unified(blocks: List[Tuple[str, str, List[str], str]],
                       repo_root: Path, force_unix: bool):
    originals: Dict[str, List[str]] = {}
    targets:   Dict[str, List[str]] = {}
    modes:     Dict[str, str] = {}
    for mode, rel, body, _src in blocks:
        if rel not in originals:
            originals[rel] = normalize_lines(read_text((repo_root / rel).resolve()), force_unix)
        if mode == "delete":
            targets[rel] = []
            modes[rel] = "delete"
        else:
            # 'new' en 'modify' reconstrueren doelbestand uit hunk-lines
            targets[rel] = extract_target_from_hunkish(body)
            modes[rel] = "new" if mode == "new" or not originals[rel] else "modify"
    return originals, targets, modes

# ==== Maak unified patch of raw regels ====
def make_unified(rel_path: str, orig: List[str], tgt: List[str],
                 repo_root: Path, mode: str, include_index: bool) -> str:
    a, b = f"a/{rel_path}", f"b/{rel_path}"
    perm = file_mode_str(repo_root / rel_path)
    hdr = [f"diff --git {a} {b}"]
    if mode == "new":
        hdr += [f"new file mode {perm}"]
        if include_index: hdr += [f"index {fake_index_hash(rel_path)}..{fake_index_hash(rel_path+'-new')} {perm}"]
        hdr += ["--- /dev/null", f"+++ {b}"]
        diff = difflib.unified_diff([], tgt, fromfile="/dev/null", tofile=b, lineterm="\n", n=3)
    elif mode == "delete":
        hdr += [f"deleted file mode {perm}"]
        if include_index: hdr += [f"index {fake_index_hash(rel_path)}..{fake_index_hash(rel_path+'-gone')} {perm}"]
        hdr += [f"--- {a}", "+++ /dev/null"]
        diff = difflib.unified_diff(orig, [], fromfile=a, tofile="/dev/null", lineterm="\n", n=3)
    else:
        if include_index: hdr += [f"index {fake_index_hash(rel_path)}..{fake_index_hash(rel_path+'-mod')} {perm}"]
        hdr += [f"--- {a}", f"+++ {b}"]
        diff = difflib.unified_diff(orig, tgt, fromfile=a, tofile=b, lineterm="\n", n=3)
    body = list(diff)
    if len(body) >= 2 and body[0].startswith('---') and body[1].startswith('+++'):
        body = body[2:]
    if not body:
        return ""
    return "\n".join(hdr + body).rstrip("\n") + "\n"

def make_raw(rel_path: str, orig: List[str], tgt: List[str], repo_root: Path, mode: str) -> str:
    src_mode = "000000" if mode == "new" else file_mode_str(repo_root / rel_path)
    dst_mode = "000000" if mode == "delete" else file_mode_str(repo_root / rel_path)
    if mode == "new":
        sha_src = "0" * 40
        sha_dst = git_blob_sha1(tgt) if tgt else "0" * 40
        status  = "A"
    elif mode == "delete":
        sha_src = git_blob_sha1(orig) if orig else "0" * 40
        sha_dst = "0" * 40
        status  = "D"
    else:
        sha_src = git_blob_sha1(orig) if orig else "0" * 40
        sha_dst = git_blob_sha1(tgt)  if tgt  else "0" * 40
        if sha_src == sha_dst and src_mode == dst_mode:
            return ""
        status = "M"
    return f":{src_mode} {dst_mode} {sha_src[:7]} {sha_dst[:7]} {status}\t{rel_path}\n"

# ==== Main ====
def main():
    # /? als help-aliased
    if "/?" in sys.argv:
        sys.argv[sys.argv.index("/?")] = "--help"

    ap = argparse.ArgumentParser(
        description="Converteer ChatGPT Begin/End Patch OF unified diffs naar git patch en/of raw.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    ap.add_argument("-i", "--input", required=True, help="Pad naar input patch/diff (verplicht)")
    ap.add_argument("-r", "--repo-root", default=".", help="Repo root")
    ap.add_argument("-o", "--output", help="Unified patch output (voor --format patch/both)")
    ap.add_argument("--format", choices=["patch","raw","both"], default="patch", help="Uitvoerformaat(ten)")
    ap.add_argument("--crlf", action="store_true", help="Normaliseer CRLF->LF voor diffberekening")
    ap.add_argument("--no-index", action="store_true", help="Sla 'index …' headers over in patch")
    args = ap.parse_args()

    repo_root = Path(args.repo_root).resolve()
    if not repo_root.exists():
        log(f"Repo root bestaat niet: {repo_root}")
        sys.exit(2)

    text = Path(args.input).read_text(encoding="utf-8", errors="replace")

    # 1) Probeer ChatGPT-stijl
    log("Stap 1/3: Parse ChatGPT of unified patch…")
    cgpt_blocks = parse_chatgpt_blocks(text)

    originals: Dict[str, List[str]] = {}
    targets:   Dict[str, List[str]] = {}
    modes:     Dict[str, str] = {}

    if cgpt_blocks:
        log(f"Gevonden ChatGPT-blokken: {len(cgpt_blocks)}")
        originals, targets, modes = build_from_chatgpt(cgpt_blocks, repo_root, force_unix=args.crlf)
    else:
        # 2) Probeer unified/generic git patch
        uni_blocks = parse_unified_patch(text)
        if not uni_blocks:
            log("Geen geldige '*** Begin Patch' of unified '---/+++' blokken gevonden.")
            sys.exit(1)
        log(f"Gevonden unified diff-blokken: {len(uni_blocks)}")
        originals, targets, modes = build_from_unified(uni_blocks, repo_root, force_unix=args.crlf)

    # 3) RAW?
    raw_out: List[str] = []
    if args.format in ("raw","both"):
        log("Genereer RAW diff regels…")
        for rel in sorted(targets.keys()):
            line = make_raw(rel, originals.get(rel, []), targets[rel], repo_root, modes.get(rel, "modify"))
            if line: raw_out.append(line)

    # 4) PATCH?
    patch_out: List[str] = []
    if args.format in ("patch","both"):
        log("Genereer unified patch…")
        for rel in sorted(targets.keys()):
            part = make_unified(rel, originals.get(rel, []), targets[rel], repo_root, modes.get(rel, "modify"), include_index=not args.no_index)
            if part: patch_out.append(part)

    # 5) Uitvoer
    if args.format == "raw":
        sys.stdout.write("".join(raw_out))
    elif args.format == "patch":
        out = "".join(patch_out)
        if args.output:
            Path(args.output).write_text(out, encoding="utf-8")
            log(f"OK: patch geschreven naar {args.output}")
        else:
            sys.stdout.write(out)
    else:  # both
        if raw_out:
            sys.stdout.write("".join(raw_out))
            if not raw_out[-1].endswith("\n"):
                sys.stdout.write("\n")
        patch = "".join(patch_out)
        if args.output:
            Path(args.output).write_text(patch, encoding="utf-8")
            log(f"OK: patch geschreven naar {args.output}")
        else:
            sys.stdout.write(patch)

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"FOUT: {e}")
        sys.exit(1)
