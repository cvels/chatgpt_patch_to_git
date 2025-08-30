#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
chatgpt_patch_to_git.py
Converteer ChatGPT '*** Begin Patch' en/of (rommelige) unified diffs naar:
  1) git-compatibele unified patch (-p)  -> --format patch
  2) git --raw regels                    -> --format raw
  3) beide                               -> --format both

Belangrijk:
- GEEN stdin fallback: -i/--input is verplicht.
- Help alias: /? werkt zoals -h/--help.
- Robuuste parser: ondersteunt
    * ChatGPT *** Begin/End Patch blokken (Update/Add/Delete File)
    * Unified diffs met of zonder 'diff --git'
    * Lege regels tussen +++ en eerste @@ (worden gestript)
    * /dev/null voor Add/Delete
- Rekent hunks opnieuw uit t.o.v. de bestanden op schijf (offsets/contexts kloppen).
- CRLF→LF normalisatie standaard AAN (--keep-crlf om uit te zetten).
- Padprefix in output configureerbaar: --emit-prefix ab | none
    * ab   -> a/… & b/…  (gebruik git apply -p1)
    * none -> geen prefix (gebruik git apply -p0)
"""

from __future__ import annotations
import argparse
import hashlib
import difflib
import os
import re
import stat
import sys
from pathlib import Path
from typing import Dict, List, Tuple

# ---------- Logging ----------
def log(msg: str) -> None:
    print(f"[chatgpt2git] {msg}", file=sys.stderr)

# ---------- Helpers ----------
def read_text(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""

def normalize_lines(s: str, force_unix: bool) -> List[str]:
    if force_unix:
        s = s.replace("\r\n", "\n")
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
    """
    Echte Git v1 blob-id: sha1('blob {size}\\0{data}')
    (We nemen '\n'.join(lines) als inhoud)
    """
    data = ("\n".join(lines)).encode("utf-8")
    header = f"blob {len(data)}\0".encode("utf-8")
    return hashlib.sha1(header + data).hexdigest()

def unprefix(line: str) -> tuple[str, str]:
    if line.startswith("+"): return ("ADD", line[1:])
    if line.startswith("-"): return ("DEL", line[1:])
    return ("CTX", line)

# ---------- Hunk-ish → doelinhoud ----------
def extract_target_from_hunkish(lines: List[str]) -> List[str]:
    """
    Interpreteer de body als DOEL-versie:
      + en ' ' → behouden, - → weglaten, @@ → overslaan.
    """
    out: List[str] = []
    for ln in lines:
        if ln.strip().startswith("@@"):
            continue
        op, body = unprefix(ln)
        if op in ("CTX", "ADD"):
            out.append(body)
    return out

# ---------- Parser 1: ChatGPT *** Begin/End Patch ----------
RE_BEGIN = re.compile(r"^\*\*\*\s+Begin Patch\s*$")
RE_END   = re.compile(r"^\*\*\*\s+End Patch\s*$")
RE_HDR   = re.compile(r"^\*\*\*\s+(Update|Add|Delete)\s+File:\s+(.+?)\s*$", re.I)

def parse_chatgpt_blocks(text: str) -> List[Tuple[str, str, List[str]]]:
    """
    -> lijst van (action, rel_path, content_lines)
       action ∈ {'update','add','delete'}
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
            while i < len(lines) and not RE_END.match(lines[i]):
                i += 1
            if i < len(lines): i += 1
            continue
        action = m.group(1).lower()
        rel    = m.group(2).strip()
        i += 1
        body: List[str] = []
        while i < len(lines) and not RE_END.match(lines[i]):
            body.append(lines[i]); i += 1
        if i < len(lines): i += 1
        blocks.append((action, rel, body))
    return blocks

# ---------- Parser 2: Unified / git-like patch ----------
RE_DIFF_GIT = re.compile(r"^diff --git a/(.+?) b/(.+?)\s*$")
RE_FROM     = re.compile(r"^---\s+(?P<from>.+?)\s*$")
RE_TO       = re.compile(r"^\+\+\+\s+(?P<to>.+?)\s*$")

def _strip_blank_between_headers_and_hunks(body: List[str]) -> List[str]:
    """
    Verwijder LEGE regels tussen '+++'-header en eerste '@@' (sanitizer).
    Laat extended headers (bv. 'index …') ongemoeid.
    """
    out: List[str] = []
    saw_hunk = False
    for ln in body:
        if not saw_hunk:
            if ln.startswith('@@'):
                saw_hunk = True
                out.append(ln)
            elif ln.strip() == "":
                # lege regel vóór eerste @@ → skip
                continue
            else:
                out.append(ln)  # extended header of ander signaal
        else:
            out.append(ln)
    return out

def parse_unified_patch(text: str) -> List[Tuple[str, str, List[str], str]]:
    """
    Parse “gewone” patch/unified diff.
    -> lijst van (mode, rel_path, body_lines, source_hint)
       mode: 'new'|'delete'|'modify'
       rel_path: doelpad (zonder a/ of b/ prefix)
       body_lines: alle regels na '+++' (inclusief @@ en +/-/spatie)
       source_hint: a/path of /dev/null (debug-info)
    """
    lines = text.splitlines()
    i, blocks = 0, []

    while i < len(lines):
        # 'diff --git' is optioneel; negeren als we hem zien
        if RE_DIFF_GIT.match(lines[i]):
            i += 1
            continue

        m_from = RE_FROM.match(lines[i])
        if not m_from:
            i += 1
            continue
        i += 1
        if i >= len(lines): break

        m_to = RE_TO.match(lines[i])
        if not m_to:
            # geen geldige to-header
            continue
        i += 1

        from_path = m_from.group("from").strip()
        to_path   = m_to.group("to").strip()

        def normp(p: str) -> str:
            if p == "/dev/null": return p
            if p.startswith("a/") or p.startswith("b/"):
                return p[2:]
            return p

        src = normp(from_path)
        dst = normp(to_path)

        # verzamel body tot volgende fileblok
        body: List[str] = []
        while i < len(lines):
            if RE_FROM.match(lines[i]) or RE_DIFF_GIT.match(lines[i]):
                break
            body.append(lines[i]); i += 1

        body = _strip_blank_between_headers_and_hunks(body)

        if src == "/dev/null" and dst != "/dev/null":
            mode, rel = "new", dst
        elif dst == "/dev/null" and src != "/dev/null":
            mode, rel = "delete", src
        else:
            mode, rel = "modify", (dst if dst != "/dev/null" else src)

        blocks.append((mode, rel, body, src))
    return blocks

# ---------- Bouw originals/targets/modes ----------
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
            targets[rel] = extract_target_from_hunkish(body)
            modes[rel] = "new" if mode == "new" or not originals[rel] else "modify"
    return originals, targets, modes

# ---------- Output: unified patch & raw ----------
def make_unified(rel_path: str, orig: List[str], tgt: List[str],
                 repo_root: Path, mode: str,
                 include_index: bool, emit_prefix: str) -> str:
    """
    emit_prefix: 'ab' of 'none'
    """
    if emit_prefix == "ab":
        a_lbl = f"a/{rel_path}"
        b_lbl = f"b/{rel_path}"
        fromfile, tofile = a_lbl, b_lbl
        fromlabel = f"--- {a_lbl}"
        tolabel   = f"+++ {b_lbl}"
        diffgit_l = f"diff --git {a_lbl} {b_lbl}"
    else:
        fromfile, tofile = rel_path, rel_path
        fromlabel = f"--- {rel_path}"
        tolabel   = f"+++ {rel_path}"
        diffgit_l = f"diff --git {rel_path} {rel_path}"

    perm = file_mode_str(repo_root / rel_path)
    hdr = [diffgit_l]

    if mode == "new":
        hdr += [f"new file mode {perm}"]
        if include_index:
            hdr += [f"index {fake_index_hash(rel_path)}..{fake_index_hash(rel_path+'-new')} {perm}"]
        hdr += ["--- /dev/null", tolabel]
        diff = difflib.unified_diff([], tgt, fromfile="/dev/null", tofile=tofile, lineterm="\n", n=3)
    elif mode == "delete":
        hdr += [f"deleted file mode {perm}"]
        if include_index:
            hdr += [f"index {fake_index_hash(rel_path)}..{fake_index_hash(rel_path+'-gone')} {perm}"]
        hdr += [fromlabel, "+++ /dev/null"]
        diff = difflib.unified_diff(orig, [], fromfile=fromfile, tofile="/dev/null", lineterm="\n", n=3)
    else:
        if include_index:
            hdr += [f"index {fake_index_hash(rel_path)}..{fake_index_hash(rel_path+'-mod')} {perm}"]
        hdr += [fromlabel, tolabel]
        diff = difflib.unified_diff(orig, tgt, fromfile=fromfile, tofile=tofile, lineterm="\n", n=3)

    body = list(diff)
    # strip de ---/+++ die difflib ook produceert (we hebben ze al in hdr)
    if len(body) >= 2 and body[0].startswith('---') and body[1].startswith('+++'):
        body = body[2:]
    if not body:
        return ""
    return "\n".join(hdr + body).rstrip("\n") + "\n"

def make_raw(rel_path: str, orig: List[str], tgt: List[str],
             repo_root: Path, mode: str) -> str:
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
            return ""  # geen verandering
        status = "M"
    return f":{src_mode} {dst_mode} {sha_src[:7]} {sha_dst[:7]} {status}\t{rel_path}\n"

# ---------- Main ----------
def main() -> None:
    # Help alias
    if "/?" in sys.argv:
        sys.argv[sys.argv.index("/?")] = "--help"

    ap = argparse.ArgumentParser(
        description="Converteer ChatGPT/unified diffs naar git patch en/of raw.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    ap.add_argument("-i", "--input", required=True, help="Pad naar input patch/diff (verplicht)")
    ap.add_argument("-r", "--repo-root", default=".", help="Repo root")
    ap.add_argument("-o", "--output", help="Unified patch output (voor --format patch/both)")
    ap.add_argument("--format", choices=["patch","raw","both"], default="patch",
                    help="Uitvoerformaat(ten)")
    ap.add_argument("--keep-crlf", action="store_true",
                    help="Behoud CRLF; standaard normaliseren we CRLF→LF voor diff-berekening")
    ap.add_argument("--no-index", action="store_true",
                    help="Sla 'index …' headers in patch over")
    ap.add_argument("--emit-prefix", choices=["ab","none"], default="ab",
                    help="Gebruik a/ en b/ prefixen (ab) of geen (none) in patch-uitvoer")
    args = ap.parse_args()

    repo_root = Path(args.repo_root).resolve()
    if not repo_root.exists():
        log(f"Repo root bestaat niet: {repo_root}")
        sys.exit(2)

    text = Path(args.input).read_text(encoding="utf-8", errors="replace")

    log("Stap 1/3: Parse ChatGPT of unified patch…")
    originals: Dict[str, List[str]] = {}
    targets:   Dict[str, List[str]] = {}
    modes:     Dict[str, str] = {}

    cgpt_blocks = parse_chatgpt_blocks(text)
    if cgpt_blocks:
        log(f"Gevonden ChatGPT-blokken: {len(cgpt_blocks)}")
        originals, targets, modes = build_from_chatgpt(
            cgpt_blocks, repo_root, force_unix=(not args.keep_crlf)
        )
    else:
        uni_blocks = parse_unified_patch(text)
        if not uni_blocks:
            log("Geen geldige '*** Begin Patch' of unified '---/+++' blokken gevonden.")
            sys.exit(1)
        log(f"Gevonden unified diff-blokken: {len(uni_blocks)}")
        originals, targets, modes = build_from_unified(
            uni_blocks, repo_root, force_unix=(not args.keep_crlf)
        )

    # RAW?
    raw_out: List[str] = []
    if args.format in ("raw", "both"):
        log("Stap 2/3: Genereer RAW diff regels…")
        for rel in sorted(targets.keys()):
            line = make_raw(rel, originals.get(rel, []), targets[rel], repo_root, modes.get(rel, "modify"))
            if line:
                raw_out.append(line)

    # PATCH?
    patch_out: List[str] = []
    if args.format in ("patch", "both"):
        log("Stap 3/3: Genereer unified patch…")
        for rel in sorted(targets.keys()):
            part = make_unified(
                rel,
                originals.get(rel, []),
                targets[rel],
                repo_root,
                modes.get(rel, "modify"),
                include_index=(not args.no_index),
                emit_prefix=args.emit_prefix,
            )
            if part:
                patch_out.append(part)

    # Uitvoer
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
