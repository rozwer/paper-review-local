#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["pymupdf>=1.26,<2", "qrcode>=8,<9"]
# ///
"""Local PDF comments with text anchors that follow manuscript revisions."""
import argparse
import difflib
import gzip
import html
import io
import re
import zipfile
import json
import os
import subprocess
import threading
import urllib.parse
import uuid
import webbrowser
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pymupdf as fitz

import review_i18n as i18n
from review_i18n import tr
import review_inputs as inputs
import review_tailscale as tailscale

SHARING = tailscale.Controller()

AVAILABLE_PDFS: dict[str, Path] = {}


def review_dir(doc_key: str) -> Path:
    pdf = AVAILABLE_PDFS[doc_key]
    return pdf.with_name(pdf.name + ".review")


_IMPORT_LOCK = threading.Lock()
_LOCK = threading.Lock()
_PDF_LOCK = threading.Lock()
_DOC_CACHE = {}       # key -> (mtime, page_count, [{"index", "width", "height"}])
_PNG_CACHE = {}       # (key, mtime, page_idx, dpi) -> bytes
_BUILD_CACHE = {}     # (key, mtime_ms) -> hydrated build dict
_DIFF_CACHE = {}      # (key, old_mtime_ms, new_mtime_ms) -> list of char opcodes
_REANCHOR_CACHE = {}  # (key, comment_id, cur_mtime_ms) -> resolved anchor dict


def _mtime_ms(mtime) -> int:
    return int(round(float(mtime) * 1000))


def _hydrate_build(doc_key: str, mtime_ms: int, lines: list[dict]) -> dict:
    """Build fast in-memory flat character arrays from line records."""
    full_chars = []
    char_meta = []  # (page, x0, y0, x1, y1, line_idx)
    line_offsets = [0]
    page_char_ranges = {}  # page -> [start, end]
    for li, ln in enumerate(lines):
        p = int(ln["p"])
        t = ln["t"]
        cboxes = ln["c"]
        s0 = len(full_chars)
        for ch, cb in zip(t, cboxes):
            full_chars.append(ch)
            char_meta.append((p, cb[0], cb[1], cb[2], cb[3], li))
        s1 = len(full_chars)
        line_offsets.append(s1)
        if s1 > s0:
            if p not in page_char_ranges:
                page_char_ranges[p] = [s0, s1]
            else:
                page_char_ranges[p][1] = s1
    return {
        "doc": doc_key,
        "mtime_ms": mtime_ms,
        "lines": lines,
        "full_text": "".join(full_chars),
        "char_meta": char_meta,
        "line_offsets": line_offsets,
        "page_char_ranges": page_char_ranges,
    }


def _extract_pdf_lines(pdf_path: Path) -> list[dict]:
    """Extract reading-order lines & per-character normalized bboxes (2-column IEEE aware)."""
    lines_out = []
    with _PDF_LOCK, fitz.open(pdf_path) as doc:
        for pno, page in enumerate(doc, 1):
            pw, ph = float(page.rect.width), float(page.rect.height)
            d = page.get_text("rawdict")
            raw_lines = []
            for b in d.get("blocks", []):
                if b.get("type") != 0:
                    continue
                for ln in b.get("lines", []):
                    chars, cboxes, spaces = [], [], []
                    for sp in ln.get("spans", []):
                        for ch in sp.get("chars", []):
                            c = ch.get("c", "")
                            if c.isspace() and chars and (not spaces or spaces[-1] != len(chars)):
                                spaces.append(len(chars))
                            if c and not c.isspace():
                                x0, y0, x1, y1 = ch["bbox"]
                                chars.append(c)
                                cboxes.append([
                                    round(max(0.0, x0 / pw), 4),
                                    round(max(0.0, y0 / ph), 4),
                                    round(min(1.0, x1 / pw), 4),
                                    round(min(1.0, y1 / ph), 4),
                                ])
                    if chars:
                        bx0 = min(r[0] for r in cboxes)
                        by0 = min(r[1] for r in cboxes)
                        bx1 = max(r[2] for r in cboxes)
                        by1 = max(r[3] for r in cboxes)
                        raw_lines.append({"p": pno, "t": "".join(chars), "spaces": spaces, "b": [bx0, by0, bx1, by1], "c": cboxes})

            for r in raw_lines:
                bx0, by0, bx1, by1 = r["b"]
                cx = 0.5 * (bx0 + bx1)
                if by1 <= 0.048 or by0 >= 0.965:
                    r["kind"] = "full"
                elif bx0 < 0.47 and bx1 > 0.53:
                    r["kind"] = "full"
                elif bx0 >= 0.495:
                    r["kind"] = "right"
                elif bx1 <= 0.505:
                    r["kind"] = "left"
                elif cx >= 0.50 and bx0 >= 0.47:
                    r["kind"] = "right"
                elif cx < 0.50 and bx1 <= 0.53:
                    r["kind"] = "left"
                else:
                    r["kind"] = "full"

            raw_lines.sort(key=lambda r: (r["b"][1], r["b"][0]))
            ordered, band = [], []

            def flush_band():
                if not band:
                    return
                left = [r for r in band if r["kind"] == "left"]
                right = [r for r in band if r["kind"] == "right"]
                if left and right and any(r["b"][0] < 0.75 for r in right):
                    left.sort(key=lambda r: (round(r["b"][1], 3), r["b"][0]))
                    right.sort(key=lambda r: (round(r["b"][1], 3), r["b"][0]))
                    ordered.extend(left)
                    ordered.extend(right)
                else:
                    band.sort(key=lambda r: (round(r["b"][1], 3), r["b"][0]))
                    ordered.extend(band)
                band.clear()

            for r in raw_lines:
                if r["kind"] == "full":
                    flush_band()
                    ordered.append(r)
                else:
                    band.append(r)
            flush_band()
            for r in ordered:
                r.pop("kind", None)
                lines_out.append(r)
    return lines_out


_INDEX_LOCK = threading.Lock()


def get_build_index(doc_key: str, mtime=None):
    with _INDEX_LOCK:
        return _load_build_index(doc_key, mtime)


def _load_build_index(doc_key: str, mtime=None):
    """Load or create a cached reading-order character/bbox index for a specific PDF build."""
    p = get_pdf_path(doc_key)
    cur_mtime = p.stat().st_mtime
    cur_ms = _mtime_ms(cur_mtime)
    target_ms = cur_ms if mtime is None else _mtime_ms(mtime)
    ck = (doc_key, target_ms)
    if ck in _BUILD_CACHE:
        return _BUILD_CACHE[ck]

    snap_file = review_dir(doc_key) / "builds" / f"{target_ms}.json.gz"
    if snap_file.exists():
        try:
            with gzip.open(snap_file, "rt", encoding="utf-8") as f:
                data = json.load(f)
            if target_ms == cur_ms and (data.get("ver", 1) < 2 or (data["lines"] and "spaces" not in data["lines"][0])):
                raise ValueError("Regenerate legacy character index with updated 2-column ordering")
            build = _hydrate_build(doc_key, target_ms, data["lines"])
            _BUILD_CACHE[ck] = build
            return build
        except Exception:
            pass

    if target_ms != cur_ms:
        return None

    lines = _extract_pdf_lines(p)
    try:
        snap_file.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(snap_file, "wt", encoding="utf-8") as f:
            json.dump({"ver": 2, "mtime_ms": target_ms, "lines": lines}, f, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        pass
    build = _hydrate_build(doc_key, target_ms, lines)
    _BUILD_CACHE[ck] = build
    return build


def capture_char_anchor(doc_key: str, page_num: int, x: float, y: float, w: float, h: float) -> dict:
    """Record exact character indices in the current PDF build for diff-based tracking."""
    try:
        build = get_build_index(doc_key)
    except Exception:
        return {}
    if not build:
        return {}
    pr = build["page_char_ranges"].get(page_num)
    if not pr:
        return {}
    p0, p1 = pr
    meta = build["char_meta"]
    is_rect = (w >= 0.008 or h >= 0.008)
    cx0, cy0 = x + w * 0.5, y + h * 0.5

    if is_rect:
        rx0, ry0, rx1, ry1 = x - 0.004, y - 0.004, x + w + 0.004, y + h + 0.004
        hits = []
        for idx in range(p0, p1):
            _, bx0, by0, bx1, by1, _ = meta[idx]
            mx, my = 0.5 * (bx0 + bx1), 0.5 * (by0 + by1)
            if rx0 <= mx <= rx1 and ry0 <= my <= ry1:
                hits.append(idx)
        if hits:
            s0, s1 = min(hits), max(hits) + 1
            ft = build["full_text"]
            return {
                "anchor_mode": "span",
                "char_start": s0,
                "char_end": s1,
                "context_before": ft[max(0, s0 - 28):s0],
                "context_after": ft[s1:s1 + 28],
            }

    # Pin or non-text box (e.g. inside a figure): anchor to nearest text char on the page
    best_idx, best_dist = None, 1e9
    for idx in range(p0, p1):
        _, bx0, by0, bx1, by1, _ = meta[idx]
        mx, my = 0.5 * (bx0 + bx1), 0.5 * (by0 + by1)
        dist = ((mx - cx0) ** 2 + (my - cy0) ** 2) ** 0.5
        if dist < best_dist:
            best_dist = dist
            best_idx = idx
    if best_idx is None:
        return {}
    _, bx0, by0, bx1, by1, li = meta[best_idx]
    ls = build["line_offsets"][li]
    le = build["line_offsets"][li + 1]
    s0 = max(ls, best_idx - 3)
    s1 = min(le, best_idx + 6)
    ft = build["full_text"]
    mode = "pin" if best_dist <= 0.055 else "offset"
    return {
        "anchor_mode": mode,
        "char_start": s0,
        "char_end": s1,
        "pin_char": best_idx,
        "pin_dx": round(cx0 - 0.5 * (bx0 + bx1), 4),
        "pin_dy": round(cy0 - 0.5 * (by0 + by1), 4),
        "context_before": ft[max(0, s0 - 28):s0],
        "context_after": ft[s1:s1 + 28],
    }


def _diff_char_opcodes(old_build: dict, new_build: dict) -> list[tuple]:
    """Fast 2-stage diff: line-level SequenceMatcher, then char-level inside replace blocks."""
    ck = (old_build["doc"], old_build["mtime_ms"], new_build["mtime_ms"])
    if ck in _DIFF_CACHE:
        return _DIFF_CACHE[ck]

    old_strs = [r["t"] for r in old_build["lines"]]
    new_strs = [r["t"] for r in new_build["lines"]]
    old_off = old_build["line_offsets"]
    new_off = new_build["line_offsets"]

    sm = difflib.SequenceMatcher(None, old_strs, new_strs, autojunk=False)
    char_ops = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        oi1, oi2 = old_off[i1], old_off[i2]
        nj1, nj2 = new_off[j1], new_off[j2]
        if tag in ("equal", "delete", "insert"):
            char_ops.append((tag, oi1, oi2, nj1, nj2))
        else:
            sub_old = "".join(old_strs[i1:i2])
            sub_new = "".join(new_strs[j1:j2])
            if len(sub_old) * len(sub_new) <= 25_000_000:
                csm = difflib.SequenceMatcher(None, sub_old, sub_new, autojunk=False)
                for ctag, a1, a2, b1, b2 in csm.get_opcodes():
                    char_ops.append((ctag, oi1 + a1, oi1 + a2, nj1 + b1, nj1 + b2))
            else:
                char_ops.append(("replace", oi1, oi2, nj1, nj2))

    if len(_DIFF_CACHE) > 64:
        _DIFF_CACHE.clear()
    _DIFF_CACHE[ck] = char_ops
    return char_ops


def _span_to_rects(build: dict, t0: int, t1: int) -> tuple[int, list[list[float]], str]:
    """Convert a character slice [t0, t1) in build into per-line normalized rects on the dominant page."""
    n = len(build["char_meta"])
    if n == 0:
        return 1, [], ""
    t0 = max(0, min(n - 1, t0))
    t1 = max(t0 + 1, min(n, t1))
    meta = build["char_meta"]
    page_counts = {}
    for idx in range(t0, t1):
        p = meta[idx][0]
        page_counts[p] = page_counts.get(p, 0) + 1
    dom_page = max(page_counts, key=page_counts.get)

    by_line = {}
    for idx in range(t0, t1):
        p, x0, y0, x1, y1, li = meta[idx]
        if p != dom_page:
            continue
        if li not in by_line:
            by_line[li] = [x0, y0, x1, y1]
        else:
            cur = by_line[li]
            cur[0] = min(cur[0], x0)
            cur[1] = min(cur[1], y0)
            cur[2] = max(cur[2], x1)
            cur[3] = max(cur[3], y1)

    rects = []
    for li in sorted(by_line):
        x0, y0, x1, y1 = by_line[li]
        px0 = max(0.0, x0 - 0.003)
        py0 = max(0.0, y0 - 0.002)
        px1 = min(1.0, x1 + 0.003)
        py1 = min(1.0, y1 + 0.002)
        rects.append([round(px0, 4), round(py0, 4), round(max(0.012, px1 - px0), 4), round(max(0.011, py1 - py0), 4)])
    snippet = build["full_text"][t0:t1][:240]
    return dom_page, rects, snippet


def _map_via_diff(comment: dict, old_build: dict, new_build: dict):
    """Map comment coordinates from old_build to new_build via character-level diff opcodes."""
    s0 = comment.get("char_start")
    s1 = comment.get("char_end")
    # If old_build exists but char_start wasn't recorded, recover it from old_build!
    if s0 is None or s1 is None:
        rec = capture_char_anchor_from_build(old_build, int(comment.get("page", 1)),
                                             float(comment.get("x", 0.5)), float(comment.get("y", 0.5)),
                                             float(comment.get("w", 0.0)), float(comment.get("h", 0.0)))
        s0, s1 = rec.get("char_start"), rec.get("char_end")
        if s0 is None or s1 is None:
            return None

    ops = _diff_char_opcodes(old_build, new_build)
    anchor_mode = comment.get("anchor_mode") or ("span" if (comment.get("w", 0) >= 0.008 or comment.get("h", 0) >= 0.008) else "pin")
    n_new = len(new_build["char_meta"])
    if n_new == 0:
        return None

    # Helper: map a single old char index to new char index + tag
    def map_point(oi: int) -> tuple[int, str]:
        for tag, oi1, oi2, nj1, nj2 in ops:
            if oi1 <= oi < oi2:
                if tag == "equal":
                    return min(n_new - 1, nj1 + (oi - oi1)), "equal"
                if tag == "replace":
                    frac = (oi - oi1) / max(1, oi2 - oi1)
                    return min(n_new - 1, nj1 + int(frac * max(0, nj2 - nj1 - 1))), "replace"
                if tag == "delete":
                    return min(n_new - 1, max(0, nj1)), "delete"
        return n_new - 1, "delete"

    # For offset pins (e.g. inside figures), track the anchor char and preserve (dx, dy)
    if anchor_mode == "offset" and comment.get("pin_char") is not None:
        new_i, tag = map_point(int(comment["pin_char"]))
        p, bx0, by0, bx1, by1, _ = new_build["char_meta"][new_i]
        nx = max(0.02, min(0.98, 0.5 * (bx0 + bx1) + float(comment.get("pin_dx", 0.0))))
        ny = max(0.02, min(0.98, 0.5 * (by0 + by1) + float(comment.get("pin_dy", 0.0))))
        w, h = float(comment.get("w", 0.0)), float(comment.get("h", 0.0))
        if w >= 0.008 or h >= 0.008:
            rx, ry = max(0.0, nx - w * 0.5), max(0.0, ny - h * 0.5)
            return {
                "anchor_status": "moved" if tag == "equal" else "rewritten",
                "disp_page": p, "disp_x": round(rx, 4), "disp_y": round(ry, 4),
                "disp_w": w, "disp_h": h, "disp_rects": [[round(rx, 4), round(ry, 4), w, h]],
                "new_quote": "",
            }
        return {
            "anchor_status": "moved" if tag == "equal" else "rewritten",
            "disp_page": p, "disp_x": round(nx, 4), "disp_y": round(ny, 4),
            "disp_w": 0.0, "disp_h": 0.0, "disp_rects": [],
            "new_quote": "",
        }

    # For text spans and text pins: collect overlapping opcodes across [s0, s1)
    span_len = max(1, s1 - s0)
    equal_chars = 0
    delete_chars = 0
    t_starts, t_ends = [], []
    del_anchor = None

    for tag, oi1, oi2, nj1, nj2 in ops:
        if oi2 <= s0 or oi1 >= s1:
            continue
        ov0, ov1 = max(s0, oi1), min(s1, oi2)
        ov_len = ov1 - ov0
        if tag == "equal":
            equal_chars += ov_len
            t_starts.append(nj1 + (ov0 - oi1))
            t_ends.append(nj1 + (ov1 - oi1))
        elif tag == "replace":
            f0 = (ov0 - oi1) / max(1, oi2 - oi1)
            f1 = (ov1 - oi1) / max(1, oi2 - oi1)
            nt0 = nj1 + int(f0 * (nj2 - nj1))
            nt1 = nj1 + max(int(f0 * (nj2 - nj1)) + 1, int(round(f1 * (nj2 - nj1))))
            t_starts.append(min(nj2, nt0))
            t_ends.append(min(nj2, max(nt0 + 1, nt1)))
        elif tag == "delete":
            delete_chars += ov_len
            if del_anchor is None:
                del_anchor = nj1

    # Pure deletion: pin right at the deletion site
    if not t_starts:
        idx = min(n_new - 1, max(0, del_anchor if del_anchor is not None else 0))
        p, bx0, by0, bx1, by1, _ = new_build["char_meta"][idx]
        return {
            "anchor_status": "deleted",
            "disp_page": p,
            "disp_x": round(bx0, 4),
            "disp_y": round(0.5 * (by0 + by1), 4),
            "disp_w": 0.0,
            "disp_h": 0.0,
            "disp_rects": [],
            "new_quote": "",
        }

    t0 = max(0, min(t_starts))
    t1 = min(n_new, max(t_ends))
    if t1 <= t0:
        t1 = min(n_new, t0 + 1)

    # Cap overly wide proportional replace spans to keep highlight crisp
    if equal_chars < 0.75 * span_len and (t1 - t0) > max(90, span_len * 3):
        mid = (t0 + t1) // 2
        half = max(24, min(60, span_len))
        t0 = max(0, mid - half)
        t1 = min(n_new, mid + half)

    status = "moved" if equal_chars >= 0.75 * span_len else "rewritten"

    if anchor_mode == "pin":
        pin_i = comment.get("pin_char")
        if pin_i is not None:
            new_i, ptag = map_point(int(pin_i))
            if ptag == "delete" and equal_chars == 0:
                status = "deleted"
        else:
            new_i = (t0 + t1) // 2
        p, bx0, by0, bx1, by1, _ = new_build["char_meta"][min(n_new - 1, max(0, new_i))]
        return {
            "anchor_status": status,
            "disp_page": p,
            "disp_x": round(0.5 * (bx0 + bx1), 4),
            "disp_y": round(0.5 * (by0 + by1), 4),
            "disp_w": 0.0,
            "disp_h": 0.0,
            "disp_rects": [],
            "new_quote": new_build["full_text"][t0:t1][:240] if status == "rewritten" else "",
        }

    dom_page, rects, new_quote = _span_to_rects(new_build, t0, t1)
    if not rects:
        return None
    ux0 = min(r[0] for r in rects)
    uy0 = min(r[1] for r in rects)
    ux1 = max(r[0] + r[2] for r in rects)
    uy1 = max(r[1] + r[3] for r in rects)
    return {
        "anchor_status": status,
        "disp_page": dom_page,
        "disp_x": round(ux0, 4),
        "disp_y": round(uy0, 4),
        "disp_w": round(ux1 - ux0, 4),
        "disp_h": round(uy1 - uy0, 4),
        "disp_rects": rects,
        "new_quote": new_quote if status == "rewritten" else "",
    }


def capture_char_anchor_from_build(build: dict, page_num: int, x: float, y: float, w: float, h: float) -> dict:
    pr = build["page_char_ranges"].get(page_num)
    if not pr:
        return {}
    p0, p1 = pr
    meta = build["char_meta"]
    is_rect = (w >= 0.008 or h >= 0.008)
    cx0, cy0 = x + w * 0.5, y + h * 0.5
    if is_rect:
        rx0, ry0, rx1, ry1 = x - 0.004, y - 0.004, x + w + 0.004, y + h + 0.004
        hits = [
            idx for idx in range(p0, p1)
            if rx0 <= 0.5 * (meta[idx][1] + meta[idx][3]) <= rx1
            and ry0 <= 0.5 * (meta[idx][2] + meta[idx][4]) <= ry1
        ]
        if hits:
            return {"char_start": min(hits), "char_end": max(hits) + 1}
    best_idx = min(
        range(p0, p1),
        key=lambda idx: (0.5 * (meta[idx][1] + meta[idx][3]) - cx0) ** 2 + (0.5 * (meta[idx][2] + meta[idx][4]) - cy0) ** 2,
        default=None,
    )
    if best_idx is None:
        return {}
    li = meta[best_idx][5]
    return {"char_start": max(build["line_offsets"][li], best_idx - 3), "char_end": min(build["line_offsets"][li + 1], best_idx + 6)}


def _ngrams(s: str, n: int = 2) -> set[str]:
    if len(s) < n:
        return {s} if s else set()
    return {s[i:i + n] for i in range(len(s) - n + 1)}


def _map_legacy_fallback(comment: dict, new_build: dict):
    """For legacy comments created before build snapshots existed: exact substring -> high-precision fuzzy line match."""
    quote = "".join((comment.get("quote") or "").split())
    if len(quote) < 4:
        return None
    orig_page = int(comment.get("page", 1))
    ox, oy = float(comment.get("x", 0.5)), float(comment.get("y", 0.5))
    is_pin = (float(comment.get("w", 0.0)) < 0.008 and float(comment.get("h", 0.0)) < 0.008)

    cand_pages = [orig_page] + [pg for pg in (orig_page - 1, orig_page + 1, orig_page - 2, orig_page + 2) if pg in new_build["page_char_ranges"]]
    ft = new_build["full_text"]

    # 1. Exact compact substring match on nearby pages
    probes = [quote[:48]]
    if len(quote) >= 12:
        probes.append(quote[:24])
        probes.append(quote[2:22])
    for pg in cand_pages:
        p0, p1 = new_build["page_char_ranges"][pg]
        seg = ft[p0:p1]
        for pr in probes:
            if len(pr) < 6:
                continue
            pos = seg.find(pr)
            if pos >= 0:
                t0 = p0 + pos
                t1 = t0 + len(pr)
                dom_page, rects, _ = _span_to_rects(new_build, t0, t1)
                if rects:
                    if is_pin:
                        r0 = rects[0]
                        return {
                            "anchor_status": "moved", "disp_page": dom_page,
                            "disp_x": round(r0[0] + r0[2] * 0.5, 4), "disp_y": round(r0[1] + r0[3] * 0.5, 4),
                            "disp_w": 0.0, "disp_h": 0.0, "disp_rects": [], "new_quote": "",
                        }
                    ux0 = min(r[0] for r in rects); uy0 = min(r[1] for r in rects)
                    ux1 = max(r[0] + r[2] for r in rects); uy1 = max(r[1] + r[3] for r in rects)
                    return {
                        "anchor_status": "moved", "disp_page": dom_page,
                        "disp_x": round(ux0, 4), "disp_y": round(uy0, 4),
                        "disp_w": round(ux1 - ux0, 4), "disp_h": round(uy1 - uy0, 4),
                        "disp_rects": rects, "new_quote": "",
                    }

    # 2. High-precision 2-gram sliding-window match on the same page (for rewritten legacy comments)
    if len(quote) < 10:
        return None
    qg = _ngrams(quote, 2)
    best = (0.0, None)
    for pg in [orig_page]:
        if pg not in new_build["page_char_ranges"]:
            continue
        pg_lines = [(li, ln) for li, ln in enumerate(new_build["lines"]) if ln["p"] == pg]
        for idx in range(len(pg_lines)):
            for span in (1, 2):
                if idx + span > len(pg_lines):
                    continue
                cand = "".join(pg_lines[k][1]["t"] for k in range(idx, idx + span))
                cg = _ngrams(cand, 2)
                if not cg:
                    continue
                score = len(qg & cg) / len(qg)
                lb = pg_lines[idx][1]["b"]
                prox = 0.04 * max(0.0, 1.0 - (abs(lb[0] - ox) + abs(lb[1] - oy)))
                if score >= 0.48 and (score + prox) > best[0]:
                    li0 = pg_lines[idx][0]
                    li1 = pg_lines[idx + span - 1][0]
                    best = (score + prox, (new_build["line_offsets"][li0], new_build["line_offsets"][li1 + 1]))

    if best[1] is not None:
        t0, t1 = best[1]
        dom_page, rects, new_q = _span_to_rects(new_build, t0, t1)
        if rects:
            if is_pin:
                r0 = rects[0]
                return {
                    "anchor_status": "rewritten", "disp_page": dom_page,
                    "disp_x": round(r0[0] + r0[2] * 0.5, 4), "disp_y": round(r0[1] + r0[3] * 0.5, 4),
                    "disp_w": 0.0, "disp_h": 0.0, "disp_rects": [], "new_quote": new_q,
                }
            ux0 = min(r[0] for r in rects); uy0 = min(r[1] for r in rects)
            ux1 = max(r[0] + r[2] for r in rects); uy1 = max(r[1] + r[3] for r in rects)
            return {
                "anchor_status": "rewritten", "disp_page": dom_page,
                "disp_x": round(ux0, 4), "disp_y": round(uy0, 4),
                "disp_w": round(ux1 - ux0, 4), "disp_h": round(uy1 - uy0, 4),
                "disp_rects": rects, "new_quote": new_q,
            }
    return None


def get_pdf_path(doc_key: str) -> Path:
    if doc_key not in AVAILABLE_PDFS:
        raise KeyError(doc_key)
    p = AVAILABLE_PDFS[doc_key]
    if not p.exists():
        raise FileNotFoundError(str(p))
    return p


def get_doc_meta(doc_key: str):
    p = get_pdf_path(doc_key)
    mtime = p.stat().st_mtime
    cached = _DOC_CACHE.get(doc_key)
    if cached and cached[0] == mtime:
        return cached
    with _PDF_LOCK, fitz.open(p) as doc:
        pages = [{"index": i + 1, "width": float(pg.rect.width), "height": float(pg.rect.height)} for i, pg in enumerate(doc)]
    meta = (mtime, len(pages), pages)
    _DOC_CACHE[doc_key] = meta
    for k in [k for k in _PNG_CACHE if k[0] == doc_key and k[1] != mtime]:
        _PNG_CACHE.pop(k, None)
    return meta


def render_page_png(doc_key: str, page_num: int, dpi: int = 168) -> tuple[bytes, float]:
    p = get_pdf_path(doc_key)
    mtime = p.stat().st_mtime
    dpi = max(96, min(240, int(dpi)))
    ck = (doc_key, mtime, page_num, dpi)
    if ck in _PNG_CACHE:
        return _PNG_CACHE[ck], mtime
    with _PDF_LOCK, fitz.open(p) as doc:
        if page_num < 1 or page_num > len(doc):
            raise IndexError("page out of range")
        page = doc[page_num - 1]
        hide_review_annotations(page)
        pix = page.get_pixmap(dpi=dpi, alpha=False)
        data = pix.tobytes("png")
    if len(_PNG_CACHE) > 96:
        _PNG_CACHE.clear()
    _PNG_CACHE[ck] = data
    return data, mtime


def extract_quote(doc_key: str, page_num: int, x: float, y: float, w: float, h: float) -> str:
    p = get_pdf_path(doc_key)
    with _PDF_LOCK, fitz.open(p) as doc:
        if page_num < 1 or page_num > len(doc):
            return ""
        page = doc[page_num - 1]
        pw, ph = float(page.rect.width), float(page.rect.height)
        if w < 0.008 and h < 0.008:
            pad_x, pad_y = 0.20, 0.020
            rx0, ry0 = max(0.0, x - pad_x) * pw, max(0.0, y - pad_y) * ph
            rx1, ry1 = min(1.0, x + pad_x) * pw, min(1.0, y + pad_y) * ph
        else:
            rx0, ry0 = max(0.0, x) * pw, max(0.0, y) * ph
            rx1, ry1 = min(1.0, x + w) * pw, min(1.0, y + h) * ph
        raw = page.get_text("text", clip=fitz.Rect(rx0, ry0, rx1, ry1)) or ""
        cleaned = " ".join(line.strip() for line in raw.splitlines() if line.strip())
        return cleaned[:260]


def save_context_snap(cid: str, doc_key: str, page_num: int, x: float, y: float, w: float, h: float) -> bool:
    """Save a crisp cropped PNG around the commented spot so rewritten text remains inspectable."""
    try:
        p = get_pdf_path(doc_key)
        with _PDF_LOCK, fitz.open(p) as doc:
            if page_num < 1 or page_num > len(doc):
                return False
            page = doc[page_num - 1]
            pw, ph = float(page.rect.width), float(page.rect.height)
            cx0 = max(0.0, x - 0.04) * pw
            cy0 = max(0.0, y - 0.025) * ph
            cx1 = min(1.0, (x + max(w, 0.02)) + 0.04) * pw
            cy1 = min(1.0, (y + max(h, 0.02)) + 0.025) * ph
            # Ensure minimum readable width
            if (cx1 - cx0) < pw * 0.38:
                mid = 0.5 * (cx0 + cx1)
                cx0 = max(0.0, mid - pw * 0.21)
                cx1 = min(pw, cx0 + pw * 0.42)
            hide_review_annotations(page)
            pix = page.get_pixmap(dpi=150, clip=fitz.Rect(cx0, cy0, cx1, cy1), alpha=False)
            (review_dir(doc_key) / "snaps").mkdir(parents=True, exist_ok=True)
            (review_dir(doc_key) / "snaps" / f"{cid}.png").write_bytes(pix.tobytes("png"))
            return True
    except Exception:
        return False


def resolve_anchor(comment: dict) -> dict:
    """Resolve current display coordinates via diff against the original PDF build (or legacy fallback)."""
    doc_key = comment["doc"]
    try:
        cur_mtime, _, _ = get_doc_meta(doc_key)
    except Exception:
        return {
            **comment, "anchor_status": "current", "disp_page": comment.get("page", 1),
            "disp_x": comment.get("x", 0.5), "disp_y": comment.get("y", 0.5),
            "disp_w": comment.get("w", 0.0), "disp_h": comment.get("h", 0.0),
            "disp_rects": [], "new_quote": "",
        }

    c_mtime = comment.get("pdf_mtime")
    cur_ms = _mtime_ms(cur_mtime)
    has_snap = (review_dir(doc_key) / "snaps" / f"{comment['id']}.png").exists()

    # Exact same build -> exact stored coordinates
    if comment.get("unplaced") or (c_mtime is not None and abs(float(c_mtime) - float(cur_mtime)) < 1e-3):
        return {
            **comment, "anchor_status": "stale" if comment.get("unplaced") else "current", "has_snap": has_snap,
            "disp_page": comment["page"], "disp_x": comment["x"], "disp_y": comment["y"],
            "disp_w": comment.get("w", 0.0), "disp_h": comment.get("h", 0.0),
            "disp_rects": comment.get("selection_rects", []), "new_quote": "",
        }

    ck = (doc_key, comment["id"], cur_ms)
    if ck in _REANCHOR_CACHE:
        return {**comment, **_REANCHOR_CACHE[ck], "has_snap": has_snap}

    found = None
    try:
        new_build = get_build_index(doc_key, cur_mtime)
        if new_build is not None:
            if c_mtime is not None:
                old_build = get_build_index(doc_key, c_mtime)
                if old_build is not None:
                    found = _map_via_diff(comment, old_build, new_build)
            if found is None:
                found = _map_legacy_fallback(comment, new_build)
    except Exception:
        found = None

    if not found:
        found = {
            "anchor_status": "stale",
            "disp_page": int(comment.get("page", 1)),
            "disp_x": comment["x"],
            "disp_y": comment["y"],
            "disp_w": comment.get("w", 0.0),
            "disp_h": comment.get("h", 0.0),
            "disp_rects": [],
            "new_quote": "",
        }
    _REANCHOR_CACHE[ck] = found
    return {**comment, **found, "has_snap": has_snap}


# Keep each thread with its standard PDF annotation. The custom key preserves
# reply boundaries and normalized coordinates when reopening in Paper Review.
_REVIEW_KEY = "PaperReviewV1"
_NO_THREADS = {}


def review_annotations(page):
    for xref, kind, _ in page.annot_xrefs():
        if kind not in (fitz.PDF_ANNOT_TEXT, fitz.PDF_ANNOT_HIGHLIGHT, fitz.PDF_ANNOT_SQUARE):
            continue
        field, raw = page.parent.xref_get_key(xref, _REVIEW_KEY)
        if field == "string":
            yield xref, raw


def hide_review_annotations(page):
    # Only modify the in-memory page. The browser draws interactive overlays.
    for xref, _ in list(review_annotations(page)):
        page.delete_annot(page.load_annot(xref))


def read_thread(raw, doc_key, page_number, mtime):
    data = json.loads(raw)

    def box(values):
        x, y, w, h = map(float, values)
        if not all(0 <= v <= 1 for v in (x, y, w, h)):
            raise ValueError("Invalid annotation coordinates")
        return [x, y, min(w, 1-x), min(h, 1-y)]

    def message(item):
        return {"guest": bool(item.get("guest")), "text": str(item["text"]), "created_at": str(item.get("created_at", "")),
                "edited_at": str(item.get("edited_at", ""))}

    x, y, w, h = box(data["box"])
    return {
        "doc": doc_key, "pdf_mtime": mtime, "page": page_number,
        "id": uuid.uuid4().hex[:10], "number": int(data["number"]),
        "x": x, "y": y, "w": w, "h": h,
        "selection_rects": [box(r) for r in data["rects"]],
        "quote": str(data["quote"]), "resolved": bool(data["resolved"]),
        "unplaced": bool(data.get("unplaced")), "ai": bool(data.get("ai")), "positive": data.get("positive") is True,
        "guest": bool(data.get("guest")), **message(data),
        "replies": [dict(message(r), id=uuid.uuid4().hex[:8]) for r in data["replies"]],
    }


def import_threads(doc_key):
    """Only seed a new local review. An existing sidecar always takes precedence."""
    path = get_pdf_path(doc_key)
    mtime = path.stat().st_mtime
    if _NO_THREADS.get(doc_key) == mtime:
        return []
    comments = []
    with _PDF_LOCK, fitz.open(path) as doc:
        for page in doc:
            for _, raw in review_annotations(page):
                comments.append(read_thread(raw, doc_key, page.number + 1, mtime))
    if not comments:
        _NO_THREADS[doc_key] = mtime
        return []
    comments.sort(key=lambda c: c["number"])
    save_comments(doc_key, comments)
    return comments


def write_thread(doc, c):
    # Never position a stale comment on an unrelated passage.
    missing = c["anchor_status"] in ("deleted", "stale") or not 1 <= c["disp_page"] <= len(doc)
    page = doc[min(len(doc), max(1, c["disp_page"])) - 1]
    width, height = page.rect.width, page.rect.height
    x, y, w, h = (c["disp_" + k] for k in ("x", "y", "w", "h"))
    rects = c["disp_rects"] if c.get("selection_rects") else []

    def pdf_rect(left, top, dx, dy):
        rect = fitz.Rect(left*width, top*height, (left+dx)*width, (top+dy)*height)
        return (rect & page.rect) * page.derotation_matrix

    if missing:
        x, y, w, h, rects = .03, .03, 0, 0, []
    if rects:
        annot = page.add_highlight_annot([pdf_rect(*r) for r in rects])
    elif w >= .008 or h >= .008:
        annot = page.add_rect_annot(pdf_rect(x, y, max(.002, w), max(.002, h)))
        annot.set_border(width=1.5)
    else:
        point = fitz.Point(x*width, y*height) * page.derotation_matrix
        bounds = page.rect * page.derotation_matrix
        origin = (max(0, min(point.x-9, bounds.width-20)), max(0, min(point.y-9, bounds.height-20)))
        annot = page.add_text_annot(origin, "", icon="Comment")

    def message(item):
        return {key: item.get(key, "") for key in ("text", "created_at", "edited_at","guest")}

    thread = {
        **message(c), "number": c["number"], "resolved": c["resolved"],
        "quote": c.get("quote", ""), "box": [x, y, w, h], "rects": rects,
        "unplaced": missing, "positive": bool(c.get("positive")), "ai": bool(c.get("ai")), "guest": bool(c.get("guest")), "replies": [message(r) for r in c.get("replies", [])],
    }
    status = tr("praise") if c.get("positive") else tr("resolved") if c["resolved"] else tr("pending")
    body = [(tr("praise") + "　" if c.get("positive") else "") + (tr("aiBadge") + "　" if c.get("ai") else "") + c["text"]]
    if missing:
        body.insert(0, tr("oldNote"))
    if thread["quote"]:
        body.append(tr("quote") + "　" + thread["quote"])
    body.extend(tr("reply") + "　" + r["text"] for r in thread["replies"])
    annot.set_info(title=f"Paper Review #{c['number']}", subject=status, content="\n\n".join(body))
    annot.set_colors(stroke=(.04, .73, .59) if c.get("positive") else (.19, .78, .53) if c["resolved"] else (1, .75, .12))
    annot.update()
    doc.xref_set_key(annot.xref, _REVIEW_KEY, fitz.get_pdf_str(json.dumps(thread, separators=(",", ":"))))


def export_review(doc_key, selection, mtime):
    path = get_pdf_path(doc_key)
    with _LOCK:
        comments = load_comments(doc_key)
    if selection == "open":
        comments = [c for c in comments if not c["resolved"] and not c.get("positive")]
    if not comments or selection not in ("open", "all"):
        raise ValueError("No comments to share")
    resolved = [resolve_anchor(c) for c in comments]
    with _PDF_LOCK, fitz.open(path) as doc:
        for page in doc:
            hide_review_annotations(page)
        for comment in resolved:
            write_thread(doc, comment)
        output = doc.tobytes(garbage=4, deflate=True)
    if path.stat().st_mtime != mtime:
        raise ValueError("PDF changed")
    return output


def load_comments(doc_key: str) -> list[dict]:
    path = review_dir(doc_key) / "review_comments.json"
    if not path.exists():
        return import_threads(doc_key)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("Invalid comment file")
    for item in data:
        if (item.get("doc") != doc_key or type(item.get("number")) is not int
                or type(item.get("page")) is not int or len(item["id"]) != 10
                or any(ch not in "0123456789abcdef" for ch in item["id"])):
            raise ValueError("Invalid comment metadata")
    return data


def save_comments(doc_key: str, comments: list[dict]):
    folder = review_dir(doc_key)
    folder.mkdir(parents=True, exist_ok=True)
    temp = folder / "review_comments.json.tmp"
    temp.write_text(json.dumps(comments, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(folder / "review_comments.json")
    lines = ["# " + tr("reviewTitle").format(doc_key), ""]
    open_c = [c for c in comments if not c.get("resolved") and not c.get("positive")]
    good_c = [c for c in comments if c.get("positive")]
    done_c = [c for c in comments if c.get("resolved")]
    groups = [("pending", open_c), ("resolved", done_c), ("praise", good_c)]
    lines.append("- " + " / ".join(f"{tr(key)} ({len(group)})" for key, group in groups))
    lines.append("")
    for key, grp in groups:
        if not grp:
            continue
        lines.append("## " + tr(key))
        lines.append("")
        for c in sorted(grp, key=lambda r: (r["doc"], r.get("page", 1), r.get("y", 0.0), r.get("created_at", ""))):
            doc = c["doc"]
            pg = c.get("page", 1)
            num = c.get("number", "?")
            kind = tr("text") if c.get("selection_rects") else tr("area") if (c.get("w", 0) >= 0.008 or c.get("h", 0) >= 0.008) else tr("pin")
            lines.append(f"### #{num} [{doc} p.{pg}・{kind}]")
            quote = (c.get("quote") or "").strip()
            if quote:
                lines.append(f"> {quote}")
                lines.append("")
            lines.append((f"**{tr('aiBadge')}** " if c.get("ai") else "") + c.get("text", "").strip())
            for rep in c.get("replies") or []:
                lines.append(f"- {tr('reply')} ({rep.get('created_at', '')[:16]}): {rep.get('text', '').strip()}")
            lines.append("")
    (folder / "review_comments.md").write_text("\n".join(lines), encoding="utf-8")


def ai_context(doc_key):
    """A single local read for agents. No model, upload or API key is required."""
    path = get_pdf_path(doc_key)
    mtime, count, _ = get_doc_meta(doc_key)
    build = get_build_index(doc_key, mtime)
    pages = [[] for _ in range(count)]
    for line in build["lines"]:
        spaces = set(line.get("spaces", ()))
        pages[line["p"] - 1].append("".join(
            (" " if index in spaces else "") + char for index, char in enumerate(line["t"])))
    with _LOCK:
        comments = load_comments(doc_key)
    threads = []
    for comment in comments:
        c = resolve_anchor(comment)
        item = {key: c.get(key) for key in ("id", "number", "text", "quote", "new_quote", "resolved",
                "anchor_status", "replies", "created_at", "edited_at")}
        item["positive"] = bool(c.get("positive"))
        item["author"] = "ai" if c.get("ai") else "guest" if c.get("guest") else "local"
        item["page"] = c["disp_page"]
        item["boxes"] = c.get("disp_rects") or [[c["disp_" + key] for key in ("x", "y", "w", "h")]]
        item["snapshot"] = str(review_dir(doc_key) / "snaps" / (c["id"] + ".png")) if c.get("has_snap") else None
        threads.append(item)
    source = inputs.source_path(path)
    if path.stat().st_mtime != mtime:
        raise ValueError("PDFが変わりました。もう一度取得してください。")
    return {"schema": "paper-review/1", "pdf": str(path), "version": _mtime_ms(mtime),
            "source_copy": str(source) if source else None, "comments": threads,
            "pages": [{"page": i, "text": "\n".join(lines)} for i, lines in enumerate(pages, 1)]}


def resolve_selected(doc_key, payload):
    ids = payload.get("ids") if isinstance(payload, dict) else None
    if (not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError("対象のコメントIDを重複なく指定してください。")
    with _LOCK:
        comments = load_comments(doc_key)
        chosen = {c["id"]: c for c in comments if c["id"] in ids}
        if (payload.get("version") != _mtime_ms(get_pdf_path(doc_key).stat().st_mtime)
                or len(chosen) != len(ids) or any(c.get("positive") for c in chosen.values())
                or ("originals" in payload and dict(payload["originals"]) !=
                    {i: c["text"] for i, c in chosen.items()})):
            raise ValueError("原稿と指摘を読み直し、解決する指摘を選び直してください。")
        changed = [i for i in ids if not chosen[i].get("resolved")]
        for i in changed:
            chosen[i]["resolved"] = True
        if changed:
            save_comments(doc_key, comments)
        return {"resolved": len(changed), "ids": changed}


def propose(doc_key, payload):
    """Resolve every quote first. Ambiguity or an obsolete draft rejects the whole batch."""
    mtime, count, _ = get_doc_meta(doc_key)
    if not isinstance(payload, dict) or payload.get("version") != _mtime_ms(mtime):
        raise ValueError("原稿の版が違います。最新のJSONを取得してください。")
    suggestions = payload.get("suggestions")
    if not isinstance(suggestions, list) or not 1 <= len(suggestions) <= 100:
        raise ValueError("suggestions に1〜100件の提案を指定してください。")
    build = get_build_index(doc_key, mtime)
    planned = {}
    for i, suggestion in enumerate(suggestions, 1):
        if not isinstance(suggestion, dict):
            raise ValueError(f"{i}件目の形式を確認してください。")
        page, quote, text = (suggestion.get(k) for k in ("page", "quote", "text"))
        if type(page) is not int or not 1 <= page <= count or not all(
                isinstance(v, str) and v.strip() for v in (text, quote)):
            raise ValueError(f"{i}件目のページ番号、引用、提案本文を確認してください。")
        compact = "".join(quote.split())
        start, end = build["page_char_ranges"].get(page, (0, 0))
        full = build["full_text"]
        a = full.find(compact, start, end)
        if a == -1:
            raise ValueError(f"{i}件目の引用が{page}ページにありません。")
        if full.find(compact, a + 1, end) != -1:
            raise ValueError(f"{i}件目の引用が複数あります。前後の文字を含めてください。")
        b = a + len(compact)
        _, rects, _ = _span_to_rects(build, a, b)
        x, y = min(r[0] for r in rects), min(r[1] for r in rects)
        w, h = max(r[0]+r[2] for r in rects)-x, max(r[1]+r[3] for r in rects)-y
        positive = suggestion.get("positive") is True
        planned[(a, b, text.strip(), positive)] = {
            "positive": positive,
            "id": uuid.uuid4().hex[:10], "doc": doc_key, "pdf_mtime": mtime,
            "page": page, "x": x, "y": y, "w": w, "h": h, "quote": quote.strip(),
            "text": text.strip(), "ai": True, "replies": [], "resolved": False,
            "created_at": datetime.now().isoformat(timespec="seconds"), "anchor_mode": "span",
            "char_start": a, "char_end": b, "selection_rects": rects,
            "context_before": full[max(0, a-28):a], "context_after": full[b:b+28],
        }
    with _LOCK:
        comments = load_comments(doc_key)
        for c in comments:
            if c.get("ai") and c.get("pdf_mtime") == mtime:
                planned.pop((c.get("char_start"), c.get("char_end"), c["text"], bool(c.get("positive"))), None)
        number = max((c["number"] for c in comments), default=0)
        for item in planned.values():
            number += 1
            item["number"] = number
            save_context_snap(item["id"], doc_key, item["page"], item["x"], item["y"], item["w"], item["h"])
            comments.append(item)
        if get_pdf_path(doc_key).stat().st_mtime != mtime:
            raise ValueError("原稿が変わりました。もう一度取得してください。")
        if planned:
            save_comments(doc_key, comments)
    return {"added": len(planned), "numbers": [c["number"] for c in planned.values()]}


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="{{lang}}">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Paper Review</title>
<style>
  :root {
    --canvas: #F3F2EE;
    --surface: #FFFFFF;
    --surface-subtle: #F8F8F6;
    --ink: #1E1919;
    --muted: #635D58;
    --border: #E2DFDA;
    --blue: #0061FF;
    --blue-hover: #0052D9;
    --blue-soft: rgba(0, 97, 255, 0.12);
    --amber: #D97706;
    --amber-fill: rgba(245, 158, 11, 0.18);
    --amber-fill-active: rgba(0, 97, 255, 0.16);
    --green: #059669;
    --stale: #7C6F64;
    --stale-bg: #F3EFEA;
    --danger: #DC2626;
    --radius: 8px;
    --shadow-page: 0 1px 4px rgba(24, 20, 18, 0.08), 0 8px 24px rgba(24, 20, 18, 0.06);
    --shadow-pop: 0 8px 28px rgba(24, 20, 18, 0.16), 0 1px 4px rgba(24, 20, 18, 0.08);
    --font: -apple-system, BlinkMacSystemFont, "Hiragino Sans", "Hiragino Kaku Gothic ProN", "Yu Gothic", "Noto Sans JP", sans-serif;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0; padding: 0; height: 100%;
    background: var(--canvas); color: var(--ink);
    font-family: var(--font); font-size: 13.5px; line-height: 1.5;
    -webkit-font-smoothing: antialiased;
  }
  .app { display: flex; flex-direction: column; height: 100vh; overflow: hidden; }
  .topbar {
    height: 52px; flex: 0 0 52px; background: var(--surface);
    border-bottom: 1px solid var(--border);
    display: flex; align-items: center; justify-content: space-between;
    padding: 0 16px; gap: 12px; z-index: 30;
  }
  .topbar-left, .topbar-center, .topbar-right { display: flex; align-items: center; gap: 8px; }
  select.doc-select {
    font: inherit; font-weight: 600; color: var(--ink); background: var(--surface-subtle);
    border: 1px solid var(--border); border-radius: 6px; padding: 4px 10px; cursor: pointer;
  }
  .page-pill { display: inline-flex; align-items: center; gap: 4px; font-variant-numeric: tabular-nums; color: var(--muted); font-size: 12.5px; padding: 0 6px; }
  .page-input { width: 40px; text-align: center; border: 1px solid var(--border); border-radius: 5px; padding: 2px 4px; font: inherit; color: var(--ink); }
  .btn {
    appearance: none; border: 1px solid var(--border); background: var(--surface); color: var(--ink);
    font: inherit; font-size: 12.5px; font-weight: 500; padding: 5px 10px; border-radius: 6px;
    cursor: pointer; display: inline-flex; align-items: center; gap: 5px;
    transition: background 0.12s, border-color 0.12s, color 0.12s;
  }
  .btn:hover { background: var(--surface-subtle); border-color: #CFCBC4; }
  .btn-primary { background: var(--blue); border-color: var(--blue); color: #fff; font-weight: 600; }
  .btn-primary:hover { background: var(--blue-hover); border-color: var(--blue-hover); }
  .btn-icon { width: 30px; height: 30px; padding: 0; justify-content: center; font-size: 14px; }
  .zoom-label { min-width: 44px; text-align: center; font-variant-numeric: tabular-nums; font-size: 12.5px; color: var(--muted); }
  .divider { width: 1px; height: 20px; background: var(--border); margin: 0 2px; }
  .hint-chip { font-size: 12px; color: var(--muted); background: var(--surface-subtle); border: 1px solid var(--border); border-radius: 6px; padding: 3px 9px; }
  .toast {
    position: fixed; bottom: 20px; left: 50%; transform: translateX(-50%) translateY(16px);
    background: #1E1919; color: #fff; padding: 8px 16px; border-radius: 8px;
    font-size: 12.5px; font-weight: 500; opacity: 0; pointer-events: none;
    transition: opacity 0.18s, transform 0.18s; z-index: 999;
  }
  .toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }

  .workspace { flex: 1; display: flex; min-height: 0; overflow: hidden; }
  .pdf-pane {
    flex: 1; overflow: auto; padding: 24px 28px 80px;
    display: flex; flex-direction: column; align-items: flex-start; gap: 20px; position: relative;
  }
  .page-wrap {
    position: relative; background: #fff; box-shadow: var(--shadow-page);
    border-radius: 2px; user-select: none; cursor: crosshair; flex-shrink: 0;
  }
  .page-wrap img { display: block; width: 100%; height: 100%; pointer-events: none; }
  .page-num-tag { position: absolute; top: -10px; left: 0; transform: translateY(-100%); font-size: 11px; color: var(--muted); font-variant-numeric: tabular-nums; }

  .overlay-layer { position: absolute; inset: 0; pointer-events: none; }
  .draft-rect { position: absolute; border: 2px solid var(--blue); background: var(--blue-soft); border-radius: 3px; pointer-events: none; }
  .ann-rect {
    position: absolute; border: 1.5px solid var(--amber); background: var(--amber-fill);
    border-radius: 3px; pointer-events: auto; cursor: pointer;
    transition: background 0.12s, border-color 0.12s, box-shadow 0.12s;
  }
  .ann-rect.moved { border-color: #0284C7; background: rgba(2, 132, 199, 0.14); }
  .ann-rect.rewritten { border: 1.5px dashed #6366F1; background: rgba(99, 102, 241, 0.12); }
  .ann-rect.stale { border: 1.5px dotted var(--stale); background: rgba(124, 111, 100, 0.10); opacity: 0.72; }
  .ann-rect.resolved { border-color: rgba(5, 150, 105, 0.55); background: rgba(5, 150, 105, 0.08); }
  .ann-rect.active { border: 2px solid var(--blue); background: var(--amber-fill-active); box-shadow: 0 0 0 3px rgba(0, 97, 255, 0.16); z-index: 6; opacity: 1; }
  .ann-pin {
    position: absolute; width: 24px; height: 24px; border-radius: 50% 50% 50% 2px;
    transform-origin: bottom left; transform: translateY(-100%) rotate(-45deg); background: var(--amber); color: #fff;
    border: 2px solid #fff; box-shadow: 0 2px 6px rgba(0, 0, 0, 0.25);
    display: flex; align-items: center; justify-content: center;
    pointer-events: auto; cursor: pointer; z-index: 5; transition: transform 0.12s, background 0.12s;
  }
  .ann-pin span { transform: rotate(45deg); font-size: 10.5px; font-weight: 700; font-variant-numeric: tabular-nums; line-height: 1; }
  .ann-pin.moved { background: #0284C7; }
  .ann-pin.rewritten { background: #6366F1; }
  .ann-pin.deleted { background: var(--danger); opacity: 0.85; }
  .ann-pin.stale { background: var(--stale); opacity: 0.65; }
  .ann-pin.resolved { background: var(--green); opacity: 0.72; }
  .ann-pin.active { background: var(--blue); z-index: 8; opacity: 1; }
  .ann-rect.text-mark, .draft-rect.text-mark {
    border: none; border-radius: 1px; box-shadow: none;
    background: rgba(255, 195, 30, 0.31);
  }
  .ann-rect.text-mark.moved { background: rgba(2, 132, 199, 0.19); }
  .ann-rect.text-mark.resolved { background: rgba(5, 150, 105, 0.18); }
  .ann-rect.text-mark.active, .draft-rect.text-mark { background: rgba(0, 97, 255, 0.22); }
  .ann-rect-badge {
    position: absolute; width: 21px; height: 21px; border-radius: 50%;
    pointer-events: auto; cursor: pointer; z-index: 5; transform: translate(-50%, -50%);
    background: var(--amber); color: #fff; border: 1.5px solid #fff; box-shadow: 0 1px 4px rgba(0,0,0,0.22);
    font-size: 10.5px; font-weight: 700; display: flex; align-items: center; justify-content: center; font-variant-numeric: tabular-nums;
  }
  .ann-rect-badge.moved { background: #0284C7; }
  .ann-rect-badge.rewritten { background: #6366F1; }
  .ann-rect-badge.stale { background: var(--stale); }
  .ann-rect-badge.resolved { background: var(--green); }
  .ann-rect-badge.active { background: var(--blue); z-index: 8; }
  .ann-rect-badge.text-mark { left: 8px; transform: translateY(-50%); }

  .composer-pop {
    position: absolute; width: 310px; background: var(--surface); border: 1px solid var(--border);
    border-radius: 10px; box-shadow: var(--shadow-pop); padding: 12px; z-index: 40; cursor: default;
  }
  .composer-quote {
    font-size: 11.5px; color: var(--muted); background: var(--surface-subtle);
    border-left: 3px solid var(--blue); padding: 5px 8px; border-radius: 0 4px 4px 0;
    margin-bottom: 8px; max-height: 62px; overflow: hidden; text-overflow: ellipsis;
  }
  .composer-pop textarea {
    width: 100%; min-height: 74px; resize: vertical; border: 1px solid var(--border);
    border-radius: 6px; padding: 8px; font: inherit; font-size: 13px; color: var(--ink); outline: none;
  }
  .composer-pop textarea:focus { border-color: var(--blue); box-shadow: 0 0 0 2px var(--blue-soft); }
  .composer-actions { display: flex; align-items: center; justify-content: space-between; margin-top: 8px; }

  .sidebar {
    width: 376px; flex: 0 0 376px; background: var(--surface);
    border-left: 1px solid var(--border); display: flex; flex-direction: column; min-height: 0;
  }
  .sidebar-header { padding: 12px 16px 10px; border-bottom: 1px solid var(--border); }
  .sidebar-title-row { display: flex; align-items: center; justify-content: space-between; margin-bottom: 10px; }
  .sidebar-title { font-weight: 700; font-size: 14px; }
  .tabs { display: flex; gap: 4px; background: var(--surface-subtle); padding: 3px; border-radius: 7px; }
  .tab {
    flex: 1; border: none; background: transparent; color: var(--muted);
    font: inherit; font-size: 12px; font-weight: 600; padding: 5px 6px; border-radius: 5px; cursor: pointer;
  }
  .tab.active { background: var(--surface); color: var(--ink); box-shadow: 0 1px 2px rgba(0,0,0,0.06); }

  .stale-banner {
    margin: 10px 12px 0;
    padding: 9px 11px;
    background: var(--stale-bg);
    border: 1px solid #DFD7CD;
    border-radius: 7px;
    font-size: 12px;
    color: var(--ink);
    display: flex;
    flex-direction: column;
    gap: 7px;
  }
  .stale-banner-actions { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
  .stale-toggle { display: inline-flex; align-items: center; gap: 5px; font-size: 11.5px; color: var(--muted); cursor: pointer; }

  .comment-list { flex: 1; overflow-y: auto; padding: 12px; display: flex; flex-direction: column; gap: 10px; }
  .empty-state { text-align: center; color: var(--muted); padding: 36px 18px; font-size: 12.5px; line-height: 1.7; }
  .card {
    border: 1px solid var(--border); border-radius: var(--radius); padding: 11px 12px;
    background: var(--surface); cursor: pointer; transition: border-color 0.12s, box-shadow 0.12s, background 0.12s;
  }
  .card:hover { border-color: #C9C4BC; }
  .card.active { border-color: var(--blue); box-shadow: 0 0 0 2px var(--blue-soft); }
  .card.resolved { background: #FAFAF8; opacity: 0.78; }
  .card.stale { border-left: 3px solid var(--stale); }
  .card-top { display: flex; align-items: center; justify-content: space-between; gap: 6px; margin-bottom: 6px; }
  .card-meta { display: flex; align-items: center; gap: 6px; font-size: 12px; color: var(--muted); flex-wrap: wrap; }
  .num-dot {
    display: inline-flex; align-items: center; justify-content: center; min-width: 20px; height: 20px; padding: 0 5px;
    border-radius: 10px; background: var(--amber); color: #fff; font-size: 11px; font-weight: 700; font-variant-numeric: tabular-nums;
  }
  .card.stale .num-dot { background: var(--stale); }
  .card.active .num-dot { background: var(--blue); }
  .card.resolved .num-dot { background: var(--green); }
  .page-tag { font-weight: 600; color: var(--ink); font-variant-numeric: tabular-nums; }
  .status-tag {
    font-size: 10.5px; font-weight: 600; padding: 1px 6px; border-radius: 4px;
    background: var(--stale-bg); color: var(--stale);
  }
  .status-tag.moved { background: #E0F2FE; color: #0369A1; }
  .status-tag.rewritten { background: #EEF2FF; color: #4F46E5; }
  .status-tag.deleted { background: #FEF2F2; color: var(--danger); }
  .card-new-quote {
    font-size: 11px; color: #4338CA; background: #F5F7FF;
    border-left: 2.5px solid #818CF8; padding: 3px 8px; margin-bottom: 7px;
    border-radius: 0 4px 4px 0; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;
  }
  .card-actions { display: flex; gap: 4px; flex-shrink: 0; align-items: flex-start; }
  .mini-btn { border: none; background: transparent; color: var(--muted); font: inherit; font-size: 11.5px; padding: 2px 6px; border-radius: 4px; cursor: pointer; white-space: nowrap; }
  .mini-btn:hover { background: var(--surface-subtle); color: var(--ink); }
  .mini-btn.resolve-on { color: var(--green); font-weight: 600; }
  .mini-btn.del:hover { color: var(--danger); background: #FEF2F2; }
  .card-quote {
    font-size: 11.5px; color: var(--muted); background: var(--surface-subtle);
    border-left: 2.5px solid #D1CCC4; padding: 4px 8px; margin-bottom: 7px;
    border-radius: 0 4px 4px 0; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;
  }
  .card-snap {
    width: 100%; border: 1px solid var(--border); border-radius: 5px; margin-bottom: 7px;
    display: block; background: #fff;
  }
  .card-text { white-space: pre-wrap; word-break: break-word; font-size: 13px; color: var(--ink); }
  .replies { margin-top: 8px; padding-top: 8px; border-top: 1px dashed var(--border); display: flex; flex-direction: column; gap: 6px; }
  .reply-item { font-size: 12px; color: var(--ink); background: var(--surface-subtle); padding: 6px 8px; border-radius: 5px; white-space: pre-wrap; }
  .reply-time { font-size: 10.5px; color: var(--muted); margin-bottom: 2px; }
  .reply-form { margin-top: 8px; display: flex; gap: 5px; }
  .reply-form input { min-width: 0; flex: 1; border: 1px solid var(--border); border-radius: 5px; padding: 5px 8px; font: inherit; font-size: 12px; outline: none; }
  .reply-form input:focus { border-color: var(--blue); }


  .page-wrap { margin-inline:auto; width:calc(min(820px, 100% - 16px) * var(--zoom)); }
  .page-wrap > img { position:absolute; inset:0; }
  @media (max-width:760px) { .page-wrap { width:calc(100% * var(--zoom)); } }
  @media (max-width: 900px) {
    .workspace { flex-direction: column; }
    .sidebar { width: 100%; flex: 0 0 42vh; border-left: none; border-top: 1px solid var(--border); }
    .hint-chip { display: none; }
  }
  @media (max-width: 760px) {
    .topbar-center, .topbar-right { gap: 4px; }
    .topbar .btn { padding: 4px 6px; font-size: 12px; }
    .pdf-pane { padding: 30px 10px 70px; }
    #zoomFit { display: none; }
  }
  [hidden] { display: none !important; }
  button:disabled { opacity: .5; cursor: default; }
  dialog { border: 1px solid var(--border); width: min(420px, 92vw); border-radius: 12px;
    padding: 22px; color: var(--ink); background: white; box-shadow: var(--shadow-pop); }
  dialog::backdrop { background: rgb(27 26 25 / 32%); }
  dialog h2 { margin: 0 0 14px; font-size: 17px; }
  dialog p, #sourceInfo { color: var(--muted); font-size: 13px; line-height: 1.65; }
  dialog textarea { width: 100%; min-height: 110px; resize: vertical; padding: 10px; font: inherit;
    border: 1px solid var(--border); border-radius: 6px; outline-color: var(--blue); }
  dialog .filename { overflow-wrap: anywhere; margin-bottom: 14px; }
  dialog a { color: var(--blue); }
  .dialog-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 18px; }
  .dialog-actions .btn { padding: 6px 14px; }
  .form-error { color: var(--danger); overflow-wrap: anywhere; }
  .field { display: block; font-weight: 600; margin: 16px 0; }
  .field input { width: 100%; margin-top: 6px; font: inherit; font-weight: 400; }
  input::file-selector-button { padding: 6px 10px; border: 1px solid var(--border);
    border-radius: 5px; background: var(--surface-subtle); cursor: pointer; margin-right: 10px; }
  .choice { display: flex; gap: 6px; align-items: center; padding: 7px 0; cursor: pointer; }
  .choice span { margin-left: auto; color: var(--muted); }
  .reply-time { display: flex; align-items: center; justify-content: space-between; }
  .topbar .btn { white-space: nowrap; }
  #openFile { color: var(--blue); font-weight: 600; }
  .welcome { margin: auto; text-align: center; }
  .welcome h1 { font-size: 20px; margin: 0 0 14px; }
  .welcome p { font-size: 13px; color: var(--muted); }
  @media (max-width: 1440px) { .hint-chip, .divider { display: none; } }
  @media (max-width: 1050px) { .topbar .btn { padding: 4px 6px; } #zoomFit { display:none; } }
  @media (max-width: 940px) {
    .topbar { flex-wrap: wrap; height: auto; flex-basis: auto; padding: 7px 10px; gap: 6px; }
    .topbar-left { width: 100%; }
    .page-pill { margin-left: auto; }
    .doc-select { flex: 1; min-width: 0; max-width: none; }
  }
  @media (max-width: 520px) {
    .topbar-left, .topbar-right, .topbar-center { gap: 4px; }
    .topbar .btn { font-size: 11.5px; padding: 5px; }
    .topbar .btn-icon { width: 24px; }
    .zoom-label { min-width: 33px; font-size: 11px; }
    .page-pill { padding: 0; }
  }
  .sidebar-footer { display:flex; gap:6px; align-items:center; padding:8px 12px; border-top:1px solid var(--border); }
  .sidebar-footer a { color:var(--muted); font-size:11px; margin-left:auto; }
  .live::before { content:""; width:8px; height:8px; background:var(--green); border-radius:50%; }
  #netDialog input, #netDialog select { width:100%; padding:8px; margin-top:5px; border-radius:6px; border:1px solid var(--border); font:inherit; font-weight:400; }
  #netQR { width:180px; display:block; margin:8px auto; }
  #netStatus { font-size:13px; overflow-wrap:anywhere; }
  #aiDialog summary { margin:16px 0 8px; cursor:pointer; }
  body[data-live] :is(#aiBtn,#openFile,#sourceBtn), body[data-live="guest"] :is(#networkBtn,.card-actions,#sharePdf,#resolveAllBtn,#resolveStaleBtn,[data-act="edit-reply"]) { display:none !important; }
  body[data-live] #docSelect { pointer-events:none; }
  @media (max-width:520px){ .sidebar-footer { padding:4px 8px; } }
  .praise { display:inline-flex; align-items:center; gap:4px; color:var(--muted); cursor:pointer; font-size:12px; white-space:nowrap; }
  .praise input { width:14px; height:14px; accent-color:#087661; margin:0; }
  .praise:has(:checked), .status-tag.positive { color:#087661; font-weight:600; }
  .status-tag.positive { background:#d9f6ef; }
  .card.positive .num-dot, .ann-pin.positive:not(.active), .ann-rect-badge.positive:not(.active) { background:#087661; }
  .ann-rect.positive:not(.active) { background:rgba(15,174,131,.17); border-color:#087661; }
  .tabs:has([data-filter=positive]:not([hidden])) .tab { padding-inline:2px; font-size:11px; white-space:nowrap; }
  .praise[hidden], .card-actions [hidden] { display:none; }
  #batchItems { margin-top:10px; max-height:48vh; overflow:auto; }
  #batchItems label { display:flex; gap:10px; align-items:flex-start; cursor:pointer; padding:10px 4px; border-top:1px solid var(--border); overflow-wrap:anywhere; white-space:pre-line; }
  #batchItems input { flex-shrink:0; margin-top:4px; }
  #batchItems small { display:block; margin-bottom:4px; color:var(--muted); }
  #language { background:var(--surface); color:var(--ink); border:1px solid var(--border); border-radius:6px; font:inherit; font-size:12px; padding:5px; cursor:pointer; }
  .topbar-left,.doc-select { min-width:0; }
  .doc-select { max-width:min(22vw,320px); text-overflow:ellipsis; }
  .topbar-center,.topbar-right,.page-pill,#language { flex-shrink:0; }
  .card-actions,.dialog-actions,.stale-banner-actions { flex-wrap:wrap; }
  .praise { white-space:normal; }
  .card-actions button { white-space:nowrap; }
  @media (max-width:1550px) { html:lang(en) :is(.hint-chip,.divider) {display:none} }
  @media (max-width:940px) { .doc-select {max-width:none} }
  @media (max-width:520px) {
    #language {font-size:11.5px;padding:4px 1px;}
    .topbar-left .page-input {width:34px; appearance:textfield;}
    .page-input::-webkit-inner-spin-button { appearance:none; }
    .sidebar-header {padding-inline:8px;}
    .tabs:has([data-filter=positive]:not([hidden])) .tab {flex:auto}
    .topbar-right {margin-left:auto;}
  }
  @media (max-width:380px) {
    .topbar {padding-inline:5px;}
    .topbar-left .doc-select {padding-inline:2px;}
    .topbar .btn {padding-inline:4px;}
    .sidebar-footer {flex-wrap:wrap}
  }
  .app { height:100dvh; }
  .pdf-pane { touch-action:pan-x pan-y; overflow-anchor:none; min-width:0; min-height:0; }
  #zoomLabel { border:0; background:none; color:var(--muted); cursor:pointer; padding:0; }
  #networkBtn.live, #netStatus { color:#087661; background:#ecf8f3; border-color:#b9e5d6; }
  #netDialog { max-height:92dvh; overflow-y:auto; }
  #netDialog h2 { margin-bottom:4px; }
  #netDialog .filename { color:var(--muted); }
  #netDialog .btn { min-height:40px; justify-content:center; }
  #netDialog .dialog-actions { gap:8px; }
  #netDialog .dialog-actions .btn { flex:auto; }
  #netDialog #netStop { color:var(--danger); }
  #netStatus { padding:9px 12px; border-radius:8px; font-weight:600; }
  #netMode { border:0; padding:0; margin:0; display:grid; gap:6px; min-width:0; }
  #netMode legend { padding:0; margin-bottom:6px; font-weight:600; }
  #netMode label { display:flex; align-items:center; gap:10px; border-radius:8px; border:1px solid var(--border); padding:10px 12px; cursor:pointer; }
  #netMode label:has(:checked) { border-color:var(--blue); background:var(--blue-soft); color:var(--blue); font-weight:600; }
  #netMode input { width:17px; height:17px; margin:0; accent-color:var(--blue); }
  #netDialog #netQR { width:min(180px,33dvh); }
  #netExpiry { display:flex; gap:6px; margin-top:6px; }
  #netExpiry button { flex:1; padding-inline:4px; }
  @media(max-width:900px) {
    #copyMd { font-size:12px; }
    #netDialog { padding:16px; }
    #netDialog .btn, #netDialog select, #netMode label { min-height:44px; }
  }
  @media(pointer:coarse) {
    input:not([type=radio]):not([type=checkbox]), textarea, #netDialog select, #netDialog input:not([type=radio]), .composer-pop textarea, .reply-form input { font-size:16px; }
  }
  .page-wrap { -webkit-user-select:none; -webkit-touch-callout:none; }
  .composer-pop textarea { -webkit-user-select:text; user-select:text; }
  .pdf-pane.marking .page-wrap { touch-action:none; cursor:crosshair; }
  .pdf-pane.marking .saved-mark { pointer-events:none; }
  .mobile-tools, #mark, #listToggle { display:none; }
  #mark[aria-pressed=true], #listToggle[aria-expanded=true] {
    background:var(--blue); color:white; border-color:var(--blue);
  }
  @media (any-pointer:coarse), (max-width:900px) {
    #mark { display:inline-flex; }
    .hint-chip, .divider { display:none; }
  }
  @media (max-width:900px) {
    .reading .topbar {
      flex-wrap:nowrap; flex:0 0 52px; padding:0 6px; gap:4px;
      white-space:nowrap; overflow-x:auto;
    }
    .reading .topbar-left { width:auto; flex:none; }
    .reading .topbar-center, .reading .topbar-right { gap:4px; margin:0; }
    .reading .page-pill { padding:0; gap:2px; }
    .reading .page-input { height:40px; width:36px; padding:0; font-size:16px; appearance:textfield; }
    .reading .topbar .btn, .mobile-tools .btn, .composer-actions .btn {
      justify-content:center; min-height:40px; padding:0 8px; font-weight:600; font-size:14px;
    }
    .reading .topbar .btn-icon { width:36px; font-size:18px; }
    #zoomLabel { display:none; }
    #zoomFit, #listToggle { display:inline-flex; }
    #networkBtn { font-size:12px; padding-inline:6px; }
    .pdf-pane { padding:8px 4px 48px; gap:28px; }
    .page-wrap { width:calc(100% * var(--zoom)); cursor:default; }
    .page-num-tag { top:-5px; }
    .page-wrap:first-child .page-num-tag { display:none; }
    .pdf-pane:not(.with-comments) :is(.ann-rect-badge, .ann-pin.saved-mark span) { display:none; }
    .pdf-pane:not(.with-comments) .ann-pin.saved-mark { width:16px; height:16px; }
    .sidebar { display:none; flex:0 0 48%; width:100%; overflow-y:auto; }
    .sidebar.shown { display:flex; }
    .sidebar .mobile-tools .btn { padding-inline:6px; font-size:12px; }
    .sidebar .mobile-tools #reloadPdf { font-size:0; }
    .sidebar .mobile-tools #sourceBtn { max-width:100px; overflow:hidden; white-space:nowrap; }
    .mobile-tools { display:flex; flex-wrap:wrap; align-items:center; gap:6px; padding:8px 10px 0; }
    .mobile-tools .doc-select { flex:1; min-width:62px; width:0; height:40px; font-size:16px; }
    #language { min-height:36px; }
    .sidebar-header { padding:8px 10px; }
    .comment-list { min-height:120px; }
    .sidebar-footer { padding-bottom:max(5px,env(safe-area-inset-bottom)); }
    .sidebar-footer .btn { min-height:34px; }
    #reloadPdf { font-size:0; gap:0; min-width:36px; }
    #reloadPdf::after { content:"↻"; font-size:20px; line-height:1; }
    /* Reserve space below the PDF so the editor and the selection never overlap. */
    .app:has(> .composer-pop) {
      padding-top:var(--editor-top,0px);
      height:calc(var(--editor-top,0px) + var(--editor-height,100dvh));
    }
    .app > .composer-pop {
      position:static; flex:none; width:auto; padding:8px 10px;
      padding-bottom:max(8px,env(safe-area-inset-bottom));
      border-radius:12px 12px 0 0; max-height:65%; overflow:auto;
    }
    .composer-pop textarea, .reply-form input { font-size:16px; }
    .composer-pop textarea { display:block; resize:none; min-height:0; height:clamp(44px,16vh,76px); }
    .app.short-editor .composer-quote { white-space:nowrap; margin-bottom:6px; padding-block:3px; }
    .app.short-editor .composer-pop { padding-block:6px; }
    .app.short-editor textarea#draftText { height:44px; }
    .app.short-editor .composer-actions { margin-top:4px; }
    .toast { max-width:96vw; white-space:normal; width:max-content; }
  }
  @media (max-width:425px) {
    .reading .topbar .btn { padding-inline:4px; font-size:13px; }
    .reading .topbar .btn-icon { width:32px; }
    .reading .topbar-center, .reading .topbar-right { gap:2px; }
    .reading .topbar #networkBtn { font-size:11.5px; }
  }
  @media (max-width:360px) {
    .reading .topbar { padding:0 3px; gap:2px; }
    .reading .topbar .btn { padding-inline:3px; font-size:12px; }
    .reading .page-input { width:30px; }
    .reading .topbar .btn-icon { width:29px; }
    .reading .topbar .page-pill { font-size:11px; }
    html:lang(en) .reading .topbar #networkBtn { font-size:11px; gap:2px; }
  }
</style>
</head>
<body>
<div class="app">
  <header class="topbar">
    <div class="topbar-left">
      <button id="openFile" class="btn">{{open}}</button>
      <select id="docSelect" class="doc-select" aria-label="{{switchPdf}}">
        <!-- documents -->
      </select>
      <button id="sourceBtn" class="btn">{{source}}</button>
      <select id="language" aria-label="{{language}}" title="{{language}}">
        <option lang="ja" value="ja">日本語</option>
        <option lang="en" value="en">English</option>
        <option lang="zh-Hans" value="zh-Hans">简体中文</option>
        <option lang="zh-Hant" value="zh-Hant">繁體中文</option>
      </select>
      <span class="page-pill">
        <input id="pageInput" aria-label="{{pageNumber}}" inputmode="numeric" class="page-input" type="number" min="1" value="1" />
        <span>/ <span id="pageTotal">-</span></span>
      </span>
    </div>

    <div class="topbar-center">
      <button id="zoomOut" class="btn btn-icon" title="{{zoomOut}}">−</button>
      <button id="zoomLabel" class="zoom-label" title="{{fit}}" aria-label="{{fit}}">100%</button>
      <button id="zoomIn" class="btn btn-icon" title="{{zoomIn}}">＋</button>
      <button id="zoomFit" class="btn">{{fit}}</button>
      <span class="divider"></span>
      <span class="hint-chip">{{hint}}</span>
    </div>

    <div class="topbar-right">
      <button class="btn" id="mark" aria-pressed="false">{{mark}}</button>
      <button class="btn" id="listToggle" aria-expanded="false" aria-controls="comments">{{list}}</button>
      <button id="reloadPdf" class="btn" title="{{refreshTitle}}">{{refresh}}</button>
      <button class="btn" id="networkBtn">Tailscale</button>
      <button id="sharePdf" class="btn btn-primary" disabled>{{share}}</button>
    </div>
  </header>

  <div class="workspace">
    <main id="pdfPane" class="pdf-pane"></main>
    <aside class="sidebar" id="comments">
      <div class="mobile-tools"></div>
      <div class="sidebar-header">
        <div class="sidebar-title-row">
          <span class="sidebar-title">{{comments}}</span>
          <div style="display:flex;align-items:center;gap:8px;">
            <span id="saveStatus" style="font-size:11.5px;color:var(--muted);">{{autosave}}</span>
            <button type="button" id="resolveAllBtn" class="btn" style="padding:2px 8px;font-size:11.5px;display:none;">{{batch}}</button>
          </div>
        </div>
        <div class="tabs">
          <button class="tab active" data-filter="open">{{pending}} (<span id="cntOpen">0</span>)</button>
          <button class="tab" data-filter="resolved">{{resolved}} (<span id="cntResolved">0</span>)</button>
          <button class="tab" hidden data-filter="positive">{{praise}} (<span id="cntPositive">0</span>)</button>
          <button class="tab" data-filter="all">{{all}} (<span id="cntAll">0</span>)</button>
        </div>
      </div>
      <div id="staleBannerHost"></div>
      <div id="commentList" class="comment-list"></div>
      <footer class="sidebar-footer">
        <button class="btn" id="aiBtn">{{ai}}</button>
        <button id="copyMd" class="btn" title="{{copyOpen}}">{{copyOpen}}</button>
        <a href="/api/software" download="paper-review-source.zip">{{code}}</a>
      </footer>
    </aside>
  </div>
</div>
<dialog id="aiDialog" aria-labelledby="aiTitle">
  <h2 id="aiTitle">{{ai}}</h2>
  <div class="filename" id="aiName"></div>
  <p>{{aiIntro}}</p>
  <label class="praise" style="margin-bottom:10px"><input type="checkbox" id="aiResolve">{{aiResolve}}</label>
  <textarea rows="6" id="aiBrief" readonly aria-label="{{prompt}}"></textarea>
  <div class="dialog-actions">
    <button class="btn" id="aiRead">{{saveJson}}</button>
    <button class="btn btn-primary" id="aiCopy">{{copyPrompt}}</button>
  </div>
  <details><summary>{{importAI}}</summary>
    <textarea rows="4" id="aiInput" aria-label="{{suggestions}}" placeholder="{{pasteJson}}"></textarea>
    <button id="aiApply" class="btn">{{addComments}}</button>
  </details>
  <div class="form-error" role="alert"></div>
  <div class="dialog-actions"><button class="btn" data-close>{{close}}</button></div>
</dialog>
<dialog id="netDialog" aria-labelledby="netTitle">
  <h2 id="netTitle">Tailscale</h2>
  <div class="filename" id="netName"></div>
  <div id="netActive" hidden>
    <div id="netStatus"></div>
    <img id="netQR" alt="{{qr}}">
    <input id="netUrl" readonly aria-label="{{link}}">
    <div class="field">{{changeDeadline}}
      <div id="netExpiry">
        <button class="btn" data-minutes="30">{{half}}</button>
        <button class="btn" data-minutes="60">{{hour}}</button>
        <button class="btn" data-minutes="180">{{hours}}</button>
      </div>
    </div>
    <div class="dialog-actions">
      <button class="btn" id="netStop">{{stop}}</button>
      <button class="btn btn-primary" id="netCopy">{{copyLink}}</button>
    </div>
  </div>
  <div id="netOptions" hidden>
    <fieldset id="netMode">
      <legend>{{mode}}</legend>
      <label><input type="radio" name="netMode" value="personal" checked>{{mine}}</label>
      <label><input type="radio" name="netMode" value="friend">{{friend}}</label>
      <label><input type="radio" name="netMode" value="send">{{taildrop}}</label>
    </fieldset>
    <label class="field" id="netLoginField" hidden>{{login}}
      <input type="email" id="netLogin" placeholder="name@example.com" autocomplete="off"></label>
    <label class="field" id="netMinutesField">{{duration}}<select id="netMinutes">
      <option value="30">{{half}}</option><option value="60" selected>{{hour}}</option><option value="180">{{hours}}</option>
    </select></label>
    <div id="netDrop" hidden>
      <label class="field">{{devices}}<select id="netDevice"></select></label>
      <label class="field">{{sendWhich}}<select id="netScope"><option value="all">{{all}}</option><option value="open">{{openOnly}}</option></select></label>
    </div>
    <p id="netHint"></p>
  </div>
  <div class="form-error" role="alert"></div>
  <div class="dialog-actions">
    <button class="btn" data-close>{{close}}</button>
    <button class="btn btn-primary" id="netStart" hidden>{{start}}</button>
  </div>
</dialog>
<dialog id="batchDialog" aria-labelledby="batchTitle">
  <form>
    <h2 id="batchTitle">{{selectFixed}}</h2>
    <label><input type="checkbox" id="batchAll"> {{selectAll}}</label>
    <div id="batchItems"></div>
    <div class="form-error" role="alert"></div>
    <div class="dialog-actions">
      <button type="button" class="btn" data-close>{{cancel}}</button>
      <button type="submit" class="btn btn-primary" id="batchSave" disabled>{{resolve}}</button>
    </div>
  </form>
</dialog>
<dialog id="editDialog" aria-labelledby="editTitle">
  <form id="editForm">
    <h2 id="editTitle">{{editComment}}</h2>
    <textarea id="editText" rows="5" required aria-label="{{editText}}"></textarea>
    <label class="praise"><input type="checkbox" id="editPositive">{{praise}}</label>
    <div class="form-error" role="alert"></div>
    <div class="dialog-actions">
      <button type="button" class="btn" data-close>{{cancel}}</button>
      <button class="btn btn-primary" type="submit">{{save}}</button>
    </div>
  </form>
</dialog>
<dialog id="shareDialog" aria-labelledby="shareTitle">
  <form id="shareForm">
    <h2 id="shareTitle">{{saveAnnotated}}</h2>
    <div id="shareName" class="filename"></div>
    <label class="choice"><input type="radio" name="scope" value="all" checked> {{allComments}} <span id="shareAll"></span></label>
    <label class="choice"><input type="radio" name="scope" value="open"> {{openOnly}} <span id="shareOpen"></span></label>
    <p>{{shareHint}}</p>
    <div class="form-error" role="alert"></div>
    <div class="dialog-actions">
      <button type="button" class="btn" data-close>{{cancel}}</button>
      <button class="btn btn-primary" type="submit">{{savePdf}}</button>
    </div>
  </form>
</dialog>
<dialog id="importDialog" aria-labelledby="importTitle">
  <form id="importForm">
    <h2 id="importTitle">{{openDoc}}</h2>
    <label id="documentField" class="field">{{formats}}
      <input type="file" name="document" accept=".pdf,.tex,.pptx" required>
    </label>
    <div id="sourceInfo" hidden>{{attached}}<br><a id="sourceLink" class="filename" download></a></div>
    <label id="sourceField" class="field"><span id="sourceLabel">{{optional}}</span>
      <input type="file" name="source" accept=".tex,.pptx">
    </label>
    <p id="importHint"></p>
    <div class="form-error" role="alert"></div>
    <div class="dialog-actions">
      <button type="button" class="btn" data-close>{{close}}</button>
      <button class="btn btn-primary" type="submit" id="importSubmit">{{open}}</button>
    </div>
  </form>
</dialog>
<div id="toast" class="toast"></div>

<script>
const ui = /* messages */ null;
const language = document.documentElement.lang;
const fmt = (pattern, ...values) => pattern.replace(/\{(\d+)\}/g, (_, i) => values[i]);
const state = {
  doc: document.getElementById("docSelect").value,
  mtime: 0,
  pages: [],
  zoom: 1.0,
  comments: [],
  filter: "open",
  showStalePins: false,
  activeId: null,
  draft: null,
};

const pdfPane = document.getElementById("pdfPane");
const commentList = document.getElementById("commentList");
const staleBannerHost = document.getElementById("staleBannerHost");
const pageInput = document.getElementById("pageInput");
const pageTotal = document.getElementById("pageTotal");
const zoomLabel = document.getElementById("zoomLabel");
const docSelect = document.getElementById("docSelect");
const toastEl = document.getElementById("toast");

const byId = id => document.getElementById(id);
const editDialog = byId("editDialog"), shareDialog = byId("shareDialog"), importDialog = byId("importDialog");
document.querySelectorAll("[data-close]").forEach(btn => btn.onclick = () => btn.closest("dialog").close());

const remote = document.body.dataset.live;
const compact = matchMedia("(max-width: 900px)");
const mark = byId("mark"), listToggle = byId("listToggle"), zoomFit = byId("zoomFit");
function setMarking(on) {
  pdfPane.classList.toggle("marking", on);
  mark.setAttribute("aria-pressed", String(on));
  mark.textContent = on ? ui.cancelMark : ui.mark;
}
function showList(on) {
  pdfPane.classList.toggle("with-comments", on);
  byId("comments").classList.toggle("shown", on);
  listToggle.setAttribute("aria-expanded", String(on));
}
mark.onclick = () => {
  if (state.draft) { byId("draftText")?.focus(); return; }
  const on = !pdfPane.classList.contains("marking");
  setMarking(on);
  if (on) {
    showList(false);
    showToast(ui.markHint);
  } else toastEl.classList.remove("show");
};
listToggle.onclick = () => {
  setMarking(false);
  toastEl.classList.remove("show");
  showList(!byId("comments").classList.contains("shown"));
};
function updateZoomLabel() {
  zoomLabel.textContent = Math.round(state.zoom * 100) + "%";
  zoomFit.textContent = compact.matches ? (state.zoom === 1 ? ui.columnFit : ui.fullFit) : ui.fit;
}
function layoutTools() {
  if (!state.doc) return;
  document.body.classList.add("reading");
  setMarking(false);
  showList(false);
  const files = [byId("openFile"), docSelect, byId("sourceBtn"), byId("language")];
  const reload = byId("reloadPdf"), share = byId("sharePdf");
  if (compact.matches) {
    document.querySelector(".mobile-tools").append(...files, reload, share);
  } else {
    document.querySelector(".page-pill").before(...files);
    byId("networkBtn").before(reload);
    byId("networkBtn").after(share);
  }
  updateZoomLabel();
  const editor = document.querySelector(".composer-pop");
  if (editor && state.draft) {
    const page = pdfPane.querySelector(`.page-wrap[data-page="${state.draft.page}"]`);
    placeComposer(editor, page);
  }
}
compact.addEventListener("change", layoutTools);
layoutTools();
function placeComposer(editor, page) {
  if (compact.matches) {
    document.querySelector(".app").appendChild(editor);
    keepEditorVisible();
  } else {
    page.appendChild(editor);
    editor.scrollIntoView({block:"nearest", inline:"nearest"});
  }
}
function keepEditorVisible() {
  const app = document.querySelector(".app");
  const v = window.visualViewport;
  if (!compact.matches || !app.querySelector(":scope > .composer-pop") || (v && v.scale !== 1)) return;
  const height = v?.height ?? innerHeight;
  app.style.setProperty("--editor-top", Math.max(0, v?.pageTop ?? 0) + "px");
  app.style.setProperty("--editor-height", height + "px");
  app.classList.toggle("short-editor", height < 440);

  // Scroll the paper, not the document or the focused textarea.
  const marks = pdfPane.querySelectorAll(".draft-rect, .ann-pin:not(.saved-mark)");
  if (!marks.length) return;
  const pane = pdfPane.getBoundingClientRect();
  const first = marks[0].getBoundingClientRect();
  const last = marks[marks.length - 1].getBoundingClientRect();
  if (first.top < pane.top + 8 || last.bottom > pane.bottom - 8) {
    const span = Math.min(pane.height, last.bottom - first.top);
    pdfPane.scrollTop += first.top - pane.top - (pane.height - span) / 2;
  }
}
window.visualViewport?.addEventListener("resize", keepEditorVisible);
window.visualViewport?.addEventListener("scroll", keepEditorVisible);

const languageMenu = byId("language");
languageMenu.value = language;
languageMenu.onchange = () => {
  const dirty = [...document.querySelectorAll("#draftText,.reply-form input")].some(el => el.value.trim());
  if (dirty && !confirm(ui.unsaved)) { languageMenu.value = language; return; }
  const next=languageMenu.value;
  document.cookie = "paper_review_lang="+next+"; Path=/; Max-Age=31536000; SameSite=Strict";
  if (state.doc) sessionStorage.setItem("selectedPDF",state.doc);
  const url = new URL(location.href);
  url.searchParams.set("lang",next);
  location.replace(url);
};
const aiDialog = byId("aiDialog"), netDialog = byId("netDialog");
function problem(dialog, text="") { dialog.querySelector(".form-error").textContent = text; }
async function copyField(field,button) {
  try {
    await navigator.clipboard.writeText(field.value);
    const old = button.textContent;
    button.textContent = ui.copied;
    setTimeout(()=>button.textContent=old,1500);
  } catch { field.focus(); field.select(); }
}
function downloadBlob(blob,name) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url; link.download = name; link.click();
  setTimeout(()=>URL.revokeObjectURL(url),60000);
}
byId("aiBtn").onclick = () => {
  const base = location.origin;
  const query = "?doc="+encodeURIComponent(state.doc)+"&lang="+language;
  byId("aiName").textContent = state.doc + " · " + fmt(ui.openCount,docComments().filter(c=>!c.resolved && !c.positive).length);
  const resolve = byId("aiResolve");
  resolve.checked = false;
  const brief = byId("aiBrief");
  const updateBrief = () => {
    brief.value = resolve.checked ? [
      ui.fix1,
      ui.fix2,
      base+"/api/ai"+query,
      ui.fix3,
      fmt(ui.fix4,JSON.stringify({version:Math.round(state.mtime*1000),ids:["<id>"]})),
      base+"/api/comments/resolve"+query,
      ui.fix5
    ].join("\n") : [
    ui.review1,
    ui.review2,
    base+"/api/ai"+query,
    ui.review3,
    JSON.stringify({version:Math.round(state.mtime*1000),suggestions:[{page:1,quote:ui.quoteExample,text:ui.commentExample}]}),
    ui.review4,
    base+"/api/ai/propose"+query,
    ].join("\n");
    brief.scrollTop=0;
  };
  resolve.onchange=updateBrief;
  updateBrief();
  problem(aiDialog);
  byId("aiInput").value = "";
  aiDialog.showModal();
  brief.scrollTop=0;
};
byId("aiCopy").onclick = () => copyField(byId("aiBrief"),byId("aiCopy"));
byId("aiRead").onclick = async () => {
  try {
    const data = await api("/api/ai");
    downloadBlob(new Blob([JSON.stringify(data,null,2)],{type:"application/json"}),state.doc+".review.json");
  } catch { problem(aiDialog,ui.jsonFailed); }
};
byId("aiApply").onclick = async () => {
  try {
    const data = JSON.parse(byId("aiInput").value);
    const result = await api("/api/ai/propose",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(data)});
    if (data.suggestions.some(s=>s.positive)) state.filter="all";
    await loadComments();
    aiDialog.close();
    showToast(fmt(ui.added,result.added));
  } catch(e) { problem(aiDialog,e instanceof SyntaxError ? ui.invalidJson : e.message); }
};

const net = (action, payload={})=>api("/api/tailscale/"+action,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)});
const selectedMode = () => byId("netMode").querySelector(":checked").value;
let devices = [];
async function chooseMode() {
  const mode = selectedMode();
  const drop = mode==="send", friend = mode==="friend";
  problem(netDialog);
  byId("netLoginField").hidden = !friend;
  byId("netMinutesField").hidden = drop;
  byId("netDrop").hidden = !drop;
  byId("netStart").textContent = drop ? ui.send : ui.start;
  byId("netStart").disabled = drop;
  byId("netHint").textContent = drop ? ui.dropHint
    : friend ? ui.friendHint
    : ui.mineHint;
  if (!drop) return;
  byId("netDevice").replaceChildren(new Option(ui.loading,""));
  try {
    devices = await net("targets");
    if (selectedMode()!=="send") return;
    byId("netDevice").replaceChildren(new Option(ui.chooseDevice,""),...devices.map((d,i)=>new Option(d.name,i)));
    if (!devices.length) problem(netDialog,ui.noDevices);
    if (!docComments().length) problem(netDialog,ui.needComments);
  } catch(e) { problem(netDialog,e.message); }
}
function displaySession(session) {
  byId("networkBtn").classList.toggle("live",!!session);
  byId("netActive").hidden = !session;
  byId("netOptions").hidden = byId("netStart").hidden = !!session;
  byId("netName").textContent = session ? session.doc : state.doc;
  if (!session && remote) {
    byId("netOptions").hidden = byId("netStart").hidden = true;
    problem(netDialog,ui.stopped);
    return;
  }
  if (!session) { byId("netMode").querySelector("[value=personal]").checked=true;chooseMode();return; }
  byId("netQR").hidden = !session.qr;
  if (session.qr) byId("netQR").src = session.qr;
  byId("netUrl").value = session.url;
  byId("netStatus").textContent = fmt(ui.until,session.guest || ui.onlyMe,new Date(session.expires).toLocaleTimeString(language));
}
byId("networkBtn").onclick = async () => {
  byId("netName").textContent = state.doc;
  byId("netOptions").hidden = byId("netActive").hidden = byId("netStart").hidden = true;
  problem(netDialog);
  netDialog.showModal();
  try { displaySession((await net("status")).session); } catch(e) { problem(netDialog,e.message); }
};
byId("netMode").onchange = chooseMode;
byId("netDevice").onchange = ()=>byId("netStart").disabled = !byId("netDevice").value || !docComments().length;
byId("netCopy").onclick = ()=>copyField(byId("netUrl"),byId("netCopy"));
async function changeSession(action) {
  problem(netDialog);
  netDialog.querySelectorAll("button,select,input").forEach(el=>el.disabled=true);
  netDialog.oncancel = e=>e.preventDefault();
  try { await action(); } catch(e) { problem(netDialog,e.message); }
  finally {
    netDialog.oncancel = null;
    netDialog.querySelectorAll("button,select,input").forEach(el=>el.disabled=false);
  }
}
byId("netStop").onclick = () => changeSession(async()=> {
  if (!confirm(ui.confirmStop)) return;
  await net("stop");
  netDialog.close();
  if (remote) {
    document.querySelector(".app").textContent = ui.stopped;
  } else {
    displaySession(null);
    showToast(ui.stopped);
  }
});
byId("netExpiry").onclick = e => {
  const minutes = Number(e.target.dataset.minutes);
  if (minutes) changeSession(async () => displaySession(await net("duration",{minutes})));
};
byId("netStart").onclick = () => changeSession(async()=> {
  const mode=selectedMode();
  if(mode==="send"){
    const device=devices[byId("netDevice").value];
    if(!device || !confirm(fmt(ui.confirmSend,device.name,state.doc))) return;
    await net("send",{device,scope:byId("netScope").value,mtime:state.mtime});
    netDialog.close();showToast(fmt(ui.sent,device.name));return;
  }
  displaySession(await net("start",{mode,login:byId("netLogin").value,minutes:Number(byId("netMinutes").value)}));
});

function setupDialog(dialog, submit) {
  const form = dialog.querySelector("form");
  const save = form.querySelector('[type="submit"]');
  const error = form.querySelector(".form-error");
  error.textContent = "";
  form.onsubmit = async e => {
    e.preventDefault();
    if (save.disabled) return;
    error.textContent = "";
    const caption = save.textContent;
    save.disabled = true;
    save.textContent = ui.busy;
    form.querySelector("[data-close]").disabled = true;
    dialog.oncancel = event => event.preventDefault();
    try {
      await submit(form);
      dialog.close();
    } catch (err) {
      error.textContent = err.message;
    } finally {
      dialog.oncancel = null;
      form.querySelector("[data-close]").disabled = false;
      save.disabled = false;
      save.textContent = caption;
    }
  };
  dialog.showModal();
}

function editMessage(comment, reply) {
  const item = reply || comment;
  const area = byId("editText");
  byId("editTitle").textContent = `#${comment.number} ${reply ? ui.editReply : ui.editComment}`;
  area.value = item.text;
  const praise = byId("editPositive");
  praise.parentElement.hidden = !!reply;
  praise.checked = !!comment.positive;
  setupDialog(editDialog, async () => {
    const text = area.value.trim();
    if (!text) throw new Error(ui.needText);
    if (text === item.text && praise.checked === !!comment.positive) return;
    let updated;
    try {
      updated = await api(`/api/comments/${comment.id}`, {
        method:"PATCH", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({text, original:item.text, reply_id:reply?.id, positive:reply ? undefined : praise.checked}),
      });
    } catch (e) {
      throw new Error(e.status === 409 ? ui.conflict : ui.editFailed);
    }
    if (!!updated.positive !== !!comment.positive) state.filter = "all";
    replaceComment(updated);
    scrollCardIntoView(comment.id);
    showToast(ui.saved);
  });
  area.focus();
  area.setSelectionRange(area.value.length, area.value.length);
  area.onkeydown = event => {
    if (!event.isComposing && (event.metaKey || event.ctrlKey) && event.key === "Enter") {
      event.preventDefault();
      area.form.requestSubmit();
    }
  };
}

byId("sharePdf").onclick = () => {
  const items = docComments();
  const count = items.filter(c=>!c.resolved && !c.positive).length;
  byId("shareName").textContent = state.doc;
  byId("shareAll").textContent = fmt(ui.count,items.length);
  byId("shareOpen").textContent = fmt(ui.count,count);
  const scope = byId("shareForm").elements.scope;
  scope[1].disabled = count === 0;
  scope.value = "all";
  setupDialog(shareDialog, async () => {
    const res = await fetch("/api/share?doc="+encodeURIComponent(state.doc), {
      method:"POST", headers:{"X-Paper-Review":"1","X-Paper-Language":language,"Content-Type":"application/json"},
      body: JSON.stringify({scope:scope.value,mtime:state.mtime}),
    });
    if (!res.ok) throw new Error(ui.pdfFailed);
    const blob = await res.blob();
    const stamp = new Date().toISOString().replace(/[-:.TZ]/g,"").slice(0,14);
    downloadBlob(blob, state.doc.replace(/(-review-\d{14})?\.pdf$/i,"") + "-review-" + stamp + ".pdf");
  });
};

function openFileDialog(attach) {
  const form = byId("importForm");
  form.reset();
  const file = form.elements.namedItem("document"), source = form.elements.namedItem("source");
  byId("importTitle").textContent = attach ? ui.source : ui.openDoc;
  byId("documentField").hidden = file.disabled = attach;
  byId("sourceInfo").hidden = !(attach && state.source);
  byId("sourceLink").textContent = state.source || "";
  byId("sourceLink").href = "/api/source?doc="+encodeURIComponent(state.doc);
  byId("sourceLabel").textContent = attach ? (state.source ? ui.changeSource : ui.addSource) : ui.optionalSource;
  const refresh = () => {
    const name = file.files[0]?.name || "";
    const isPdf = /\.pdf$/i.test(name);
    byId("sourceField").hidden = source.disabled = !attach && !isPdf;
    source.required = attach;
    byId("importSubmit").disabled = attach ? !source.files.length : !name;
    byId("importSubmit").textContent = attach ? ui.attach : ui.open;
    byId("importHint").textContent = attach || isPdf
      ? ui.sourceHint
      : /\.tex$/i.test(name) ? ui.texHint
      : /\.pptx$/i.test(name) ? ui.pptxHint
      : ui.copyHint;
  };
  source.onchange = file.onchange = refresh;
  refresh();
  setupDialog(importDialog, async () => {
    const res = await fetch(attach ? "/api/source?doc="+encodeURIComponent(state.doc) : "/api/import", {
      method:"POST",headers:{"X-Paper-Review":"1","X-Paper-Language":language},body:new FormData(form),
    });
    const result = await res.json();
    if (!res.ok) throw new Error(result.error);
    if (attach) {
      setSource(source.files[0].name);
      showToast(ui.attachedOk);
    } else {
      sessionStorage.setItem("selectedPDF",result.doc);
      location.reload();
    }
  });
}
function setSource(name) {
  state.source = name;
  byId("sourceBtn").textContent = name ? fmt(ui.sourceName,name.split(".").pop().toUpperCase()) : ui.source;
  byId("sourceBtn").title = name || ui.addSource;
}
byId("openFile").onclick = () => openFileDialog(false);
byId("sourceBtn").onclick = () => openFileDialog(true);

let toastTimer = null;
function showToast(msg) {
  toastEl.textContent = msg;
  toastEl.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toastEl.classList.remove("show"), 2200);
}

async function api(url, opts = {}) {
  const request = new URL(url, location.href);
  request.searchParams.set("doc", state.doc);
  const res = await fetch(request, { ...opts, headers: { ...opts.headers, "X-Paper-Review": "1", "X-Paper-Language": language } });
  if (!res.ok) {
    const error = new Error((await res.json().catch(()=>({}))).error || ui.failed);
    error.status = res.status;
    throw error;
  }
  return res.json();
}

async function loadDocument(forceReload = false) {
  const meta = await api(`/api/doc?doc=${encodeURIComponent(state.doc)}`);
  setSource(meta.source);
  state.revision = meta.revision;
  byId("networkBtn").classList.toggle("live",meta.live);
  state.mtime = meta.mtime;
  state.pages = meta.pages;
  pageTotal.textContent = String(meta.pages.length);
  pageInput.max = String(meta.pages.length);
  renderPages();
  await loadComments();
  if (forceReload) showToast(fmt(ui.reloaded,state.doc));
}

async function loadComments() {
  const firstLoad = !state.comments.length;
  state.comments = await api("/api/comments");
  if (firstLoad && state.comments.some(c=>c.positive)) state.filter="all";
  renderSidebar();
  renderOverlays();
}

// The index uses the same reading order and character offsets as revision tracking.
let indexVersion = null;
let textReady;
const pageLines = new Map();
function loadTextIndex() {
  if (indexVersion === state.mtime) return;
  const version = indexVersion = state.mtime;
  pageLines.clear();
  textReady = api(`/api/text?v=${version}`).then(lines => {
    if (version !== state.mtime) return;
    let offset = 0;
    for (const line of lines) {
      line.start = offset;
      line.chars = Array.from(line.t);
      offset += line.c.length;
      if (!pageLines.has(line.p)) pageLines.set(line.p, []);
      pageLines.get(line.p).push(line);
    }
  }).catch(() => {
    indexVersion = null;
    showToast(ui.noText);
  });
}

function characterAt(page, x, y, nearOnly, yTolerance = 0) {
  let best = null, distance = Infinity;
  for (const line of pageLines.get(page) || []) {
    const [l,t,r,b] = line.b;
    if (nearOnly && (x < l-.004 || x > r+.004 || y < t-yTolerance || y > b+yTolerance)) continue;
    const dy = Math.max(t-y, y-b, 0);
    const dx = Math.max(l-x, x-r, 0);
    const score = dy*5 + dx + Math.abs(y-(t+b)/2)*.15;
    if (score >= distance) continue;
    distance = score;
    best = line;
  }
  if (!best) return null;
  let index = null, gap = Infinity;
  best.c.forEach(([l,t,r,b], i) => {
    const d = Math.max(l-x, x-r, 0);
    if (d < gap) { gap = d; index = best.start + i; }
  });
  return nearOnly && gap > .004 ? null : index;
}

function textSelection(page, a, b) {
  const start = Math.min(a,b), end = Math.max(a,b)+1;
  const rects = [], pieces = [];
  for (const line of pageLines.get(page)) {
    const lo = Math.max(0, start-line.start), hi = Math.min(line.c.length, end-line.start);
    if (lo >= hi) continue;
    const boxes = line.c.slice(lo,hi);
    const x = Math.min(...boxes.map(r=>r[0])), y = Math.min(...boxes.map(r=>r[1]));
    const right = Math.max(...boxes.map(r=>r[2])), bottom = Math.max(...boxes.map(r=>r[3]));
    rects.push([x,y,right-x,bottom-y]);
    let piece = "";
    for (let i=lo; i<hi; i++) {
      if (i>lo && line.spaces?.includes(i)) piece += " ";
      piece += line.chars[i];
    }
    pieces.push(piece);
  }
  const x = Math.min(...rects.map(r=>r[0])), y = Math.min(...rects.map(r=>r[1]));
  const w = Math.max(...rects.map(r=>r[0]+r[2]))-x, h = Math.max(...rects.map(r=>r[1]+r[3]))-y;
  const quote = pieces.join("\n").replace(/([a-zA-Z0-9.,])\n(?=[a-zA-Z0-9])/g, "$1 ").replace(/\n/g, "");
  return {page, x, y, w, h, rects, quote, selection:[start,end]};
}

function drawDraft(layer, rects, textMode) {
  layer.querySelectorAll(".draft-rect").forEach(el => el.remove());
  for (const [x,y,w,h] of rects) {
    const el = document.createElement("div");
    el.className = textMode ? "draft-rect text-mark" : "draft-rect";
    Object.assign(el.style, { left: x*100+"%", top: y*100+"%", width: w*100+"%", height: h*100+"%" });
    layer.appendChild(el);
  }
}

function renderPages() {
  setMarking(false);
  document.querySelector(".app > .composer-pop")?.remove();
  state.draft = null;
  loadTextIndex();
  pdfPane.style.setProperty("--zoom",state.zoom);
  pdfPane.innerHTML = "";
  for (const pg of state.pages) {
    const wrap = document.createElement("div");
    wrap.className = "page-wrap";
    wrap.dataset.page = String(pg.index);
    wrap.style.aspectRatio = pg.width+" / "+pg.height;

    const tag = document.createElement("div");
    tag.className = "page-num-tag";
    tag.textContent = `p.${pg.index}`;
    wrap.appendChild(tag);

    const img = document.createElement("img");
    img.loading = pg.index <= 3 ? "eager" : "lazy";
    img.alt = `Page ${pg.index}`;
    img.src = `/api/page?doc=${encodeURIComponent(state.doc)}&page=${pg.index}&v=${state.mtime}`;
    wrap.appendChild(img);

    const ov = document.createElement("div");
    ov.className = "overlay-layer";
    wrap.appendChild(ov);

    attachDrawHandlers(wrap, pg.index);
    pdfPane.appendChild(wrap);
  }
  updateZoomLabel();
}

function attachDrawHandlers(wrap, pageNum) {
  let pointer = null;
  let sx = 0, sy = 0;
  let forceBox = false, yTolerance = 0;
  const layer = wrap.querySelector(".overlay-layer");
  function position(e) {
    const bounds = wrap.getBoundingClientRect();
    return [Math.max(0, Math.min(1, (e.clientX-bounds.left)/bounds.width)),
            Math.max(0, Math.min(1, (e.clientY-bounds.top)/bounds.height))];
  }
  function selectionAt(x, y) {
    const first = forceBox ? null : characterAt(pageNum, sx, sy, true, yTolerance);
    if (first === null) return null;
    return textSelection(pageNum, first, characterAt(pageNum, x, y, false));
  }
  function cancelDraw() {
    pointer = null;
    if (cancelDrawing === cancelDraw) cancelDrawing = null;
    drawDraft(layer, [], false);
  }
  function cancelPointer(e) {
    if (pointer !== e.pointerId) return;
    cancelDraw();
    setMarking(false);
  }
  wrap.addEventListener("pointercancel", cancelPointer);
  wrap.addEventListener("lostpointercapture", cancelPointer);

  wrap.addEventListener("pointerdown", (e) => {
    if (e.button !== 0 || !e.isPrimary || pinch || pointer !== null) return;
    if (e.pointerType === "touch" && !pdfPane.classList.contains("marking")) return;
    if (e.target.closest(".composer-pop, .ann-pin, .ann-rect, .ann-rect-badge")) return;
    if (e.pointerType !== "touch") closeComposer();
    [sx,sy] = position(e);
    forceBox = e.shiftKey;
    // Allow a fingertip to land just above or below a line, even at full-page scale.
    yTolerance = e.pointerType === "touch" ? 3 / wrap.clientHeight : 0;
    pointer = e.pointerId;
    cancelDrawing = cancelDraw;
    wrap.setPointerCapture(e.pointerId);
  });

  wrap.addEventListener("pointermove", (e) => {
    if (pinch || !e.isPrimary || (pointer !== null && e.pointerId !== pointer)) return;
    const [x,y] = position(e);
    if (pointer === null) {
      wrap.style.cursor = !e.shiftKey && characterAt(pageNum,x,y,true) !== null ? "text" : "crosshair";
      return;
    }
    const selected = selectionAt(x,y);
    drawDraft(layer, selected?.rects || [[Math.min(x,sx),Math.min(y,sy),Math.abs(x-sx),Math.abs(y-sy)]], !!selected);
  });

  wrap.addEventListener("pointerup", async (e) => {
    if (pointer !== e.pointerId) return;
    pointer = null;
    setMarking(false);
    toastEl.classList.remove("show");
    cancelDrawing = null;
    if (pinch) return;
    if (e.pointerType === "touch") closeComposer();
    wrap.releasePointerCapture(e.pointerId);
    const [cx,cy] = position(e);
    const w = Math.abs(cx-sx), h = Math.abs(cy-sy);
    const tapSlop = e.pointerType === "touch" ? 6 : 4;
    const isPin = w * wrap.clientWidth < tapSlop && h * wrap.clientHeight < tapSlop;
    if (!isPin && !forceBox) await textReady;
    if (!wrap.isConnected) return;
    let draft = isPin ? null : selectionAt(cx,cy);
    if (!draft) {
      draft = {
        page: pageNum, x: isPin ? sx : Math.min(sx,cx), y: isPin ? sy : Math.min(sy,cy),
        w: isPin ? 0 : w, h: isPin ? 0 : h, quote: "",
      };
      try {
        const q = await api(`/api/quote?page=${pageNum}&x=${draft.x}&y=${draft.y}&w=${draft.w}&h=${draft.h}`);
        draft.quote = q.quote || "";
      } catch (_) {}
    }
    if (!wrap.isConnected) return;
    state.draft = draft;
    renderOverlays();
    openComposer(wrap, draft);
  });
}

function closeComposer() {
  document.querySelectorAll(".composer-pop").forEach((el) => el.remove());
  if (state.draft) { state.draft = null; renderOverlays(); }
}

function openComposer(wrap, draft) {
  document.querySelectorAll(".composer-pop").forEach((el) => el.remove());
  const pop = document.createElement("div");
  pop.className = "composer-pop";

  const width = wrap.clientWidth;
  const height = wrap.clientHeight;
  const left = draft.x * width;
  const right = (draft.x + draft.w) * width;
  const limit = Math.max(6, width - 318);
  const side = right + 320 < width ? right + 8 : (left > 320 ? left - 318 : left);
  pop.style.left = Math.max(6, Math.min(limit, side)) + "px";
  const bottom = (draft.y + draft.h) * height;
  if (bottom + 225 > height && draft.y * height > 225) {
    pop.style.bottom = (height - draft.y * height + 8) + "px";
  } else {
    pop.style.top = Math.max(0, Math.min(bottom + 8, height - 220)) + "px";
  }

  pop.innerHTML = `
    ${draft.quote ? `<div class="composer-quote">${escapeHtml(draft.quote)}</div>` : ""}
    <textarea id="draftText" placeholder="{{draft}}"></textarea>
    <div class="composer-actions">
      <label class="praise"><input type="checkbox" id="draftPositive">{{praise}}</label>
      <div style="display:flex;gap:6px;">
        <button type="button" class="btn" id="cancelDraft">{{cancel}}</button>
        <button type="button" class="btn btn-primary" id="submitDraft" title="{{postShortcut}}">{{post}}</button>
      </div>
    </div>
  `;
  placeComposer(pop, wrap);

  const ta = pop.querySelector("#draftText");
  const praise = pop.querySelector("#draftPositive");
  praise.onchange = () => {
    ta.placeholder = praise.checked ? ui.draftPraise : ui.draft;
    if (!compact.matches) ta.focus({preventScroll:true});
  };
  if (!compact.matches) ta.focus({preventScroll:true});
  const submit = async () => {
    const text = ta.value.trim();
    if (!text) { ta.focus(); return; }
    const button = pop.querySelector("#submitDraft");
    if (button.disabled) return;
    button.disabled = true;
    let created;
    try {
      created = await api("/api/comments", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          pdf_mtime: state.mtime, page: draft.page,
          x: draft.x, y: draft.y, w: draft.w, h: draft.h,
          quote: draft.quote, selection: draft.selection, text, positive:praise.checked,
        }),
      });
    } catch (error) {
      button.disabled = false;
      showToast(error.status === 409
        ? ui.changed
        : ui.writeFailed);
      return;
    }
    if (created.positive || (state.filter !== "open" && state.filter !== "all")) state.filter = "all";
    state.comments.push(created);
    state.activeId = created.id;
    state.draft = null;
    pop.remove();
    renderSidebar();
    renderOverlays();
    scrollCardIntoView(created.id);
    showToast(fmt(ui.savedNumber,created.number));
  };
  pop.querySelector("#cancelDraft").onclick = closeComposer;
  pop.querySelector("#submitDraft").onclick = submit;
  ta.addEventListener("keydown", (ev) => {
    if ((ev.metaKey || ev.ctrlKey) && ev.key === "Enter") { ev.preventDefault(); submit(); }
    if (ev.key === "Escape") { ev.preventDefault(); closeComposer(); }
  });
}

function docComments() {
  return state.comments.filter((c) => (c.doc) === state.doc);
}

function visibleComments() {
  const list = docComments();
  if (state.filter === "open") return list.filter((c) => !c.resolved && !c.positive);
  if (state.filter === "resolved") return list.filter((c) => c.resolved);
  if (state.filter === "positive") return list.filter(c=>c.positive);
  return list;
}

function renderOverlays() {
  const byPage = new Map();
  for (const c of visibleComments()) {
    const isStale = c.anchor_status === "stale";
    if (isStale && !state.showStalePins && c.id !== state.activeId) continue;
    const pg = c.disp_page || c.page;
    if (!byPage.has(pg)) byPage.set(pg, []);
    byPage.get(pg).push(c);
  }
  document.querySelectorAll(".page-wrap").forEach((wrap) => {
    const pageNum = Number(wrap.dataset.page);
    const ov = wrap.querySelector(".overlay-layer");
    ov.innerHTML = "";

    if (state.draft && state.draft.page === pageNum) {
      if (state.draft.rects || state.draft.w > 0 || state.draft.h > 0) {
        const {x,y,w,h,rects} = state.draft;
        drawDraft(ov, rects || [[x,y,w,h]], !!rects);
      } else {
        const p = document.createElement("div");
        p.className = "ann-pin active";
        p.style.left = `${state.draft.x * 100}%`;
        p.style.top = `${state.draft.y * 100}%`;
        p.innerHTML = "<span>+</span>";
        ov.appendChild(p);
      }
    }

    for (const c of (byPage.get(pageNum) || [])) {
      const isActive = c.id === state.activeId;
      const x = c.disp_x ?? c.x, y = c.disp_y ?? c.y, w = c.disp_w ?? c.w, h = c.disp_h ?? c.h;
      const st = c.anchor_status || "current";
      const stCls = st !== "current" ? ` ${st}` : "";
      const rects = Array.isArray(c.disp_rects) && c.disp_rects.length ? c.disp_rects : null;
      const isRect = Boolean(rects) || (w || 0) >= 0.008 || (h || 0) >= 0.008;
      if (isRect && st !== "deleted") {
        const list = rects || [[x, y, w, h]];
        const textMark = c.selection_rects?.length > 0;
        const style = `${stCls}${c.positive ? " positive" : c.resolved ? " resolved" : ""}${isActive ? " active" : ""}${textMark ? " text-mark" : ""}`;
        list.forEach((rc, idx) => {
          const el = document.createElement("div");
          el.className = "ann-rect saved-mark" + style;
          el.style.left = `${rc[0] * 100}%`; el.style.top = `${rc[1] * 100}%`;
          el.style.width = `${rc[2] * 100}%`; el.style.height = `${rc[3] * 100}%`;
          el.onclick = (e) => { e.stopPropagation(); selectComment(c.id, false); };
          if (idx === 0) {
            // Anchor to the page, not a pixel offset measured inside the highlight.
            const badge = document.createElement("div");
            badge.className = "ann-rect-badge saved-mark" + style;
            badge.textContent = c.number;
            if (!textMark) badge.style.left = `${rc[0] * 100}%`;
            badge.style.top = `${(rc[1] + (textMark ? rc[3] / 2 : 0)) * 100}%`;
            badge.onclick = el.onclick;
            ov.appendChild(badge);
          }
          ov.appendChild(el);
        });
      } else {
        const pin = document.createElement("div");
        pin.className = `ann-pin saved-mark${stCls}${c.positive ? " positive" : c.resolved ? " resolved" : ""}${isActive ? " active" : ""}`;
        pin.style.left = `${x * 100}%`; pin.style.top = `${y * 100}%`;
        pin.innerHTML = `<span>${c.number}</span>`;
        pin.onclick = (e) => { e.stopPropagation(); selectComment(c.id, false); };
        ov.appendChild(pin);
      }
    }
  });
}

function chooseResolved(items) {
  const all=byId("batchAll"), list=byId("batchItems"), save=byId("batchSave");
  list.replaceChildren();
  const boxes = items.slice().sort((a,b)=>a.number-b.number).map(c=>{
    const label=document.createElement("label"), box=document.createElement("input");
    const text=document.createElement("span"), meta=document.createElement("small");
    box.type="checkbox";
    box.value=c.id;
    box.checked=true;
    meta.textContent="#"+c.number+"　p."+(c.disp_page||c.page)+(c.ai?" · "+ui.aiBadge:"");
    text.append(meta,c.text);
    label.append(box,text);
    list.append(label);
    return box;
  });
  const selected=()=>boxes.filter(b=>b.checked).map(b=>b.value);
  const update=()=>{
    const n=selected().length;
    save.disabled=!n;
    save.textContent=n?fmt(ui.resolveCount,n):ui.resolve;
    all.checked=n===boxes.length;
    all.indeterminate=n>0 && n<boxes.length;
  };
  all.onchange=()=>{ boxes.forEach(b=>b.checked=all.checked);update(); };
  list.onchange=update;
  update();
  setupDialog(byId("batchDialog"),async()=>{
    const ids=selected();
    const result=await api("/api/comments/resolve",{
      method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify({ids,version:Math.round(state.mtime*1000),
        originals:items.filter(c=>ids.includes(c.id)).map(c=>[c.id,c.text])})
    });
    await loadComments();
    showToast(fmt(ui.resolvedCount,result.resolved));
  });
}

function renderSidebar() {
  const all = docComments();
  const openItems = all.filter((c) => !c.resolved && !c.positive);
  byId("sharePdf").disabled = !all.length;
  const openCnt = openItems.length;
  const positives = all.filter(c=>c.positive).length;
  const resCnt = all.length - openCnt - positives;
  byId("cntPositive").textContent = positives;
  byId("cntPositive").parentElement.hidden = !positives;
  if (!positives && state.filter==="positive") state.filter = "all";
  document.querySelectorAll(".tab").forEach(b=>b.classList.toggle("active",b.dataset.filter===state.filter));
  document.getElementById("cntOpen").textContent = String(openCnt);
  document.getElementById("cntResolved").textContent = String(resCnt);
  document.getElementById("cntAll").textContent = String(all.length);

  const resolveAllBtn = document.getElementById("resolveAllBtn");
  if (openCnt > 0) {
    resolveAllBtn.style.display = "inline-flex";
    resolveAllBtn.textContent = `${ui.batch} (${openCnt})`;
    resolveAllBtn.onclick = () => chooseResolved(openItems);
  } else {
    resolveAllBtn.style.display = "none";
  }

  // Stale banner when PDF was rebuilt and old open comments no longer match text
  const staleOpen = openItems.filter((c) => c.anchor_status === "stale");
  if (staleOpen.length > 0 && state.filter !== "resolved") {
    staleBannerHost.innerHTML = `
      <div class="stale-banner">
        <div>${fmt(ui.oldWarning,staleOpen.length)}</div>
        <div class="stale-banner-actions">
          <label class="stale-toggle">
            <input type="checkbox" id="toggleStalePins" ${state.showStalePins ? "checked" : ""} />
            {{showOld}}
          </label>
          <button type="button" class="btn" id="resolveStaleBtn" style="padding:3px 9px;font-size:11.5px;">{{oldBatch}}</button>
        </div>
      </div>
    `;
    document.getElementById("toggleStalePins").onchange = (e) => {
      state.showStalePins = e.target.checked;
      renderOverlays();
    };
    document.getElementById("resolveStaleBtn").onclick = async () => {
      await api(`/api/comments/resolve-stale?doc=${encodeURIComponent(state.doc)}`, { method: "POST" });
      await loadComments();
      showToast(fmt(ui.oldDone,staleOpen.length));
    };
  } else {
    staleBannerHost.innerHTML = "";
  }

  const items = visibleComments().slice().sort((a, b) => ((a.disp_page || a.page) - (b.disp_page || b.page)) || ((a.disp_y ?? a.y) - (b.disp_y ?? b.y)) || (a.number - b.number));
  if (!items.length) {
    commentList.innerHTML = `
      <div class="empty-state">
        {{empty}}<br />
        ${compact.matches ? ui.markHint : ui.emptyHint}
      </div>
    `;
    return;
  }

  commentList.innerHTML = "";
  for (const c of items) {
    const st = c.anchor_status || "current";
    const isStale = st === "stale";
    const card = document.createElement("div");
    card.className = `card${isStale ? " stale" : ""}${c.positive ? " positive" : c.resolved ? " resolved" : ""}${c.id === state.activeId ? " active" : ""}`;
    card.dataset.id = c.id;

    const badgeMap = {
      moved: `<span class="status-tag moved">{{moved}}</span>`,
      rewritten: `<span class="status-tag rewritten">{{rewritten}}</span>`,
      deleted: `<span class="status-tag deleted">{{deleted}}</span>`,
      stale: `<span class="status-tag">{{stale}}</span>`,
    };
    const statusBadge = badgeMap[st] || "";

    const snapHtml = (c.has_snap && (st === "rewritten" || st === "deleted" || isStale || c.id === state.activeId))
      ? `<img class="card-snap" src="/api/snap/${encodeURIComponent(c.id)}?doc=${encodeURIComponent(c.doc)}" alt="{{snapshot}}" loading="lazy" />`
      : "";

    const newQuoteHtml = (st === "rewritten" && c.new_quote && c.new_quote !== c.quote)
      ? `<div class="card-new-quote">{{newQuote}}: ${escapeHtml(c.new_quote)}</div>`
      : "";

    const repliesHtml = (c.replies || []).map((r) => `
      <div class="reply-item"><div class="reply-time">${r.guest ? ui.guest+" · " : ""}${escapeHtml((r.created_at || "").slice(5, 16).replace("T", " "))}${r.edited_at ? " "+ui.edited : ""}<button type="button" class="mini-btn" data-act="edit-reply">{{edit}}</button></div><span class="reply-body">${escapeHtml(r.text)}</span></div>
    `).join("");

    card.innerHTML = `
      <div class="card-top">
        <div class="card-meta">
          <span class="num-dot">#${c.number}</span>
          <span class="page-tag">p.${c.disp_page || c.page}</span>
          ${c.ai ? '<span class="status-tag rewritten">{{aiBadge}}</span>' : c.guest ? '<span class="status-tag moved">{{guest}}</span>' : ""}
          ${c.positive ? '<span class="status-tag positive">{{praise}}</span>' : ""}
          ${statusBadge}
          <span>${escapeHtml((c.created_at || "").slice(5, 16).replace("T", " "))}${c.edited_at ? " "+ui.edited : ""}</span>
        </div>
        <div class="card-actions">
          <button type="button" class="mini-btn" data-act="edit">{{edit}}</button>
          <button type="button" class="mini-btn ${c.resolved ? "resolve-on" : ""}" data-act="toggle" ${c.positive ? "hidden" : ""}>
            ${c.resolved ? ui.reopen : ui.markDone}
          </button>
          <button type="button" class="mini-btn del" data-act="delete">{{delete}}</button>
        </div>
      </div>
      ${snapHtml}
      ${c.quote ? `<div class="card-quote">${escapeHtml(c.quote)}</div>` : ""}
      ${newQuoteHtml}
      <div class="card-text">${escapeHtml(c.text)}</div>
      ${repliesHtml ? `<div class="replies">${repliesHtml}</div>` : ""}
      <form class="reply-form">
        <input type="text" placeholder="{{addReply}}" />
        <button type="submit" class="btn" style="padding:3px 8px;font-size:11.5px;">{{reply}}</button>
      </form>
    `;

    card.addEventListener("click", (e) => {
      if (e.target.closest("button") || e.target.closest("input")) return;
      selectComment(c.id, true);
    });
    card.querySelector('[data-act="edit"]').onclick = () => editMessage(c);
    card.querySelectorAll('[data-act="edit-reply"]').forEach((btn, i) => {
      btn.onclick = () => editMessage(c, c.replies[i]);
    });
    card.querySelector('[data-act="toggle"]').onclick = async () => {
      const updated = await api(`/api/comments/${c.id}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ resolved: !c.resolved }),
      });
      replaceComment(updated);
    };
    card.querySelector('[data-act="delete"]').onclick = async () => {
      if (!confirm(fmt(ui.confirmDelete,c.number))) return;
      await api(`/api/comments/${c.id}`, { method: "DELETE" });
      state.comments = state.comments.filter((x) => x.id !== c.id);
      if (state.activeId === c.id) state.activeId = null;
      renderSidebar();
      renderOverlays();
      showToast(fmt(ui.deletedNumber,c.number));
    };
    card.querySelector(".reply-form").onsubmit = async (e) => {
      e.preventDefault();
      const inp = e.target.querySelector("input");
      const text = inp.value.trim();
      if (!text) return;
      const updated = await api(`/api/comments/${c.id}/reply`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text }),
      });
      replaceComment(updated);
    };
    commentList.appendChild(card);
  }
}

function replaceComment(updated) {
  const idx = state.comments.findIndex((x) => x.id === updated.id);
  if (idx >= 0) state.comments[idx] = updated;
  renderSidebar();
  renderOverlays();
}

function selectComment(id, scrollPdf) {
  if (compact.matches) showList(true);
  setMarking(false);
  state.activeId = id;
  renderSidebar();
  renderOverlays();
  scrollCardIntoView(id);
  if (scrollPdf) {
    const c = state.comments.find((x) => x.id === id);
    if (c) scrollToPage(c.disp_page || c.page, c.disp_y ?? c.y, c.disp_x ?? c.x);
  }
}

function scrollCardIntoView(id) {
  const el = commentList.querySelector(`.card[data-id="${CSS.escape(id)}"]`);
  if (el) el.scrollIntoView({ block: "nearest", behavior: "smooth" });
}

function scrollToPage(pageNum, yFrac = 0, xFrac = null) {
  const wrap = pdfPane.querySelector(`.page-wrap[data-page="${pageNum}"]`);
  if (!wrap) return;
  const top = wrap.offsetTop + Math.max(0, yFrac * wrap.offsetHeight - pdfPane.clientHeight * .25);
  const left = xFrac == null ? pdfPane.scrollLeft : wrap.offsetLeft + xFrac * wrap.offsetWidth - pdfPane.clientWidth / 2;
  pdfPane.scrollTo({ top: Math.max(0, top - 16), left: Math.max(0, left), behavior: "smooth" });
  pageInput.value = String(pageNum);
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (m) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[m]));
}

document.querySelectorAll(".tab").forEach((btn) => {
  btn.onclick = () => {
    document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    state.filter = btn.dataset.filter;
    renderSidebar();
    renderOverlays();
  };
});

docSelect.onchange = async () => {
  closeComposer();
  sessionStorage.setItem("selectedPDF", docSelect.value);
  location.reload();
};

pageInput.onchange = () => {
  const n = Math.max(1, Math.min(state.pages.length || 1, Number(pageInput.value) || 1));
  scrollToPage(n, 0);
};

pdfPane.addEventListener("scroll", () => {
  const mid = pdfPane.scrollTop + pdfPane.clientHeight * 0.3;
  let cur = 1;
  pdfPane.querySelectorAll(".page-wrap").forEach((w) => {
    if (w.offsetTop <= mid) cur = Number(w.dataset.page);
  });
  if (document.activeElement !== pageInput) pageInput.value = String(cur);
});

// Keep the same point on the paper under the fingers, even across page gaps.
function paperPoint(x, y) {
  const page = document.elementFromPoint(x, y)?.closest(".page-wrap")
    || Array.from(pdfPane.children).find(w => w.getBoundingClientRect().bottom >= y)
    || pdfPane.lastElementChild;
  const rect = page.getBoundingClientRect();
  return { page, u:(x-rect.left)/rect.width, v:(y-rect.top)/rect.height };
}
function zoomAt(scale, x, y, anchor) {
  if (!state.pages.length) return;
  const pane = pdfPane.getBoundingClientRect();
  const atTop = y == null && pdfPane.scrollTop === 0;
  x ??= pane.left + pdfPane.clientWidth / 2;
  y ??= pane.top + Math.min(100, pdfPane.clientHeight / 4);
  const { page, u, v } = anchor || paperPoint(x, y);
  state.zoom = Math.max(.6, Math.min(5, scale));
  pdfPane.style.setProperty("--zoom", state.zoom);
  updateZoomLabel();
  const after = page.getBoundingClientRect();
  pdfPane.scrollLeft += after.left + u * after.width - x;
  if (!atTop) pdfPane.scrollTop += after.top + v * after.height - y;
}
byId("zoomIn").onclick = () => zoomAt(+(state.zoom + .15).toFixed(2));
byId("zoomOut").onclick = () => zoomAt(+(state.zoom - .15).toFixed(2));
zoomLabel.onclick = () => zoomAt(1);
zoomFit.onclick = () => {
  const column = compact.matches && state.zoom === 1;
  zoomAt(column ? 2.25 : 1);
  if (column) {
    const page = pdfPane.firstElementChild;
    pdfPane.scrollLeft = page.offsetLeft + .28 * page.offsetWidth - pdfPane.clientWidth / 2;
  }
};
pdfPane.addEventListener("wheel", e => {
  if (!e.ctrlKey && !e.metaKey) return;
  e.preventDefault();
  const delta = e.deltaY * (e.deltaMode === 1 ? 16 : 1);
  zoomAt(state.zoom * Math.exp(-delta * .01), e.clientX, e.clientY);
}, {passive:false});

let pinch = null;
let cancelDrawing = null;
function twoFingers(e) {
  const [a,b] = e.touches;
  return {x:(a.clientX+b.clientX)/2, y:(a.clientY+b.clientY)/2,
    distance:Math.max(1, Math.hypot(a.clientX-b.clientX, a.clientY-b.clientY))};
}
pdfPane.addEventListener("touchstart", e => {
  // A tap used to draw a pin must not also click the highlight beneath it.
  if (e.touches.length === 1 && pdfPane.classList.contains("marking")
      && e.target.closest(".page-wrap") && !e.target.closest(".composer-pop") && e.cancelable) {
    e.preventDefault();
  }
  if (e.touches.length !== 2 || e.target.closest(".composer-pop") || !state.pages.length) return;
  if (e.cancelable) e.preventDefault();
  const point = twoFingers(e);
  pinch = { ...point, zoom:state.zoom, anchor:paperPoint(point.x, point.y) };
  cancelDrawing?.();
  if (state.draft) renderOverlays();
}, {passive:false});
pdfPane.addEventListener("touchmove", e => {
  if (!pinch || e.touches.length !== 2) return;
  if (e.cancelable) e.preventDefault();
  const next = twoFingers(e);
  const scale = pinch.zoom * next.distance / pinch.distance;
  zoomAt(Math.abs(scale - 1) < .015 ? 1 : scale, next.x, next.y, pinch.anchor);
}, {passive:false});
for (const name of ["touchend","touchcancel"]) {
  pdfPane.addEventListener(name, e => { if (e.touches.length < 2) pinch = null; });
}
// Safari on a Mac sends gesture events for trackpad pinches.
let gestureZoom;
pdfPane.addEventListener("gesturestart", e => {
  e.preventDefault();
  gestureZoom = state.zoom;
});
pdfPane.addEventListener("gesturechange", e => {
  e.preventDefault();
  if (!pinch && gestureZoom && e.scale) zoomAt(gestureZoom * e.scale, e.clientX, e.clientY);
});
document.getElementById("reloadPdf").onclick = () => loadDocument(true);

document.getElementById("copyMd").onclick = async () => {
  const openItems = docComments().filter((c) => !c.resolved && !c.positive).sort((a, b) => (a.page - b.page) || (a.y - b.y));
  if (!openItems.length) { showToast(ui.noOpen); return; }
  const md = openItems.map((c) => {
    const q = c.quote ? `> ${c.quote}\n` : "";
    return `- **[${c.doc} p.${c.disp_page || c.page} #${c.number}]**\n${q}  ${c.text.replace(/\n/g, "\n  ")}`;
  }).join("\n\n");
  try {
    await navigator.clipboard.writeText(md);
    showToast(fmt(ui.copiedOpen,openItems.length));
  } catch (_) {
    showToast(ui.copyFailed);
  }
};

setInterval(async () => {
  if (!state.doc || !pdfPane.isConnected || document.querySelector("dialog[open]")) return;
  try {
    const meta = await api(`/api/doc?doc=${encodeURIComponent(state.doc)}`);
    if (state.draft || document.querySelector(".reply-form input:focus,dialog[open]")) return;
    if (meta.source !== state.source) setSource(meta.source);
    byId("networkBtn").classList.toggle("live", meta.live);
    if (meta.revision !== state.revision && ![...document.querySelectorAll(".reply-form input")].some(input => input.value)) {
      await loadComments();
      state.revision = meta.revision;
    }
    if (meta.mtime && meta.mtime !== state.mtime) {
      state.mtime = meta.mtime;
      state.pages = meta.pages;
      pageTotal.textContent = String(meta.pages.length);
      pageInput.max = String(meta.pages.length);
      renderPages();
      await loadComments();
      showToast(fmt(ui.updated,state.doc));
    }
  } catch (_) {
    if (remote) byId("saveStatus").textContent = ui.offline;
  }
}, 3500);

if (remote) docSelect.disabled = true;
const previous = sessionStorage.getItem("selectedPDF");
if ([...docSelect.options].some(o => o.value === previous)) {
  state.doc = docSelect.value = previous;
}
window.addEventListener("unhandledrejection", () => showToast(ui.checkHost));
if (!state.doc) {
  document.querySelector(".sidebar").hidden = true;
  document.querySelectorAll(".topbar-right,.topbar-center,.topbar-left > :not(#openFile,#language)").forEach(el=>el.hidden=true);
  pdfPane.innerHTML = '<div class="welcome"><h1>Paper Review</h1><button class="btn btn-primary" id="firstOpen">{{openDoc}}</button><p>{{formats}}</p></div>';
  byId("firstOpen").onclick = () => openFileDialog(false);
} else loadDocument(false).catch(() => {
  pdfPane.textContent = ui.loadFailed;
});
</script>
</body>
</html>
"""


class ReviewHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send_json(self, obj, status=HTTPStatus.OK):
        if status >= 400 and isinstance(obj, dict) and "error" in obj:
            obj = {**obj, "error": i18n.error(str(obj["error"]))}
        if self.live:
            for item in obj if isinstance(obj, list) else [obj]:
                if isinstance(item, dict) and "anchor_status" in item:
                    item["has_snap"] = False
                    item.pop("context_before", None)
                    item.pop("context_after", None)
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(body.decode("utf-8"))

    def _live_access(self, live):
        login = self.headers.get("Tailscale-User-Login", "").strip().casefold()
        if (not live.active() or not login or login not in (live.owner, live.guest)
                or self.headers.get("Host") != live.host or not self.path.startswith(live.prefix + "/")):
            return False
        self.path = self.path[len(live.prefix):]
        parsed = urllib.parse.urlsplit(self.path)
        self.doc_key = live.doc
        if parsed.netloc or urllib.parse.parse_qs(parsed.query).get("doc", [live.doc]) != [live.doc]:
            return False
        self.guest = login != live.owner
        route = parsed.path
        if self.command == "GET":
            return route in {"/", "/api/doc", "/api/page", "/api/comments", "/api/text", "/api/quote", "/api/software"}
        if self.command == "POST":
            if route == "/api/comments" or re.fullmatch(r"/api/comments/[0-9a-f]{10}/reply", route):
                return True
            return not self.guest and route in {
                "/api/share", "/api/comments/resolve", "/api/comments/resolve-all", "/api/comments/resolve-stale",
                "/api/tailscale/status", "/api/tailscale/duration", "/api/tailscale/stop",
            }
        return (not self.guest and self.command in {"PATCH", "DELETE"}
                and bool(re.fullmatch(r"/api/comments/[0-9a-f]{10}", route)))

    def parse_request(self):
        if not super().parse_request():
            return False
        i18n.current.set(i18n.select(self.headers, self.path))
        self.live = getattr(self.server, "review", None)
        self.guest = False
        if self.command != "GET" and self.headers.get("X-Paper-Review") != "1":
            self.send_error(HTTPStatus.FORBIDDEN)
            return False
        if self.live:
            if not self._live_access(self.live):
                self.send_error(HTTPStatus.FORBIDDEN)
                return False
            return True
        local_hosts = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
        if os.environ.get("PORTLESS_URL"):
            local_hosts.add(urllib.parse.urlsplit(os.environ["PORTLESS_URL"]).netloc)
        if self.headers.get("Host") not in local_hosts:
            self.send_error(HTTPStatus.FORBIDDEN)
            return False
        if self.headers.get("Tailscale-User-Login"):
            self.send_error(HTTPStatus.FORBIDDEN)
            return False
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        route = urllib.parse.urlparse(self.path).path
        self.doc_key = query.get("doc", [next(iter(AVAILABLE_PDFS), "")])[0]
        if route in ("/", "/index.html", "/api/import", "/api/software"):
            return True
        if self.doc_key not in AVAILABLE_PDFS:
            self.send_error(HTTPStatus.NOT_FOUND)
            return False
        return True

    def do_GET(self):
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        doc_key = self.doc_key

        if path in ("/", "/index.html"):
            names = [doc_key] if self.live else list(AVAILABLE_PDFS)
            options = "".join(f'<option value="{html.escape(name)}">{html.escape(name)}</option>' for name in names)
            page = i18n.render(HTML_PAGE)
            if self.live:
                role = "guest" if self.guest else "owner"
                page = page.replace("<body>", f'<body data-live="{role}">').replace("/api/", self.live.prefix + "/api/")
            raw = page.replace("<!-- documents -->", options).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        if path == "/api/ai":
            try:
                self._send_json(ai_context(doc_key))
            except (ValueError, OSError, RuntimeError) as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
            return

        if path == "/api/software":
            root = Path(__file__).resolve().parent
            files = ("review_server.py", "review_inputs.py", "review_tailscale.py", "review_i18n.py", "messages.json", "README.md", "LICENSE")
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for name in files:
                    if (root / name).is_file():
                        archive.write(root / name, name)
            data = buffer.getvalue()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", 'attachment; filename="paper-review-source.zip"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/source":
            source = inputs.source_path(get_pdf_path(doc_key))
            if not source:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            data = source.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/octet-stream")
            name = urllib.parse.quote(source.name)
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{name}")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/doc":
            try:
                mtime, n_pages, pages = get_doc_meta(doc_key)
                source = None if self.live else inputs.source_path(get_pdf_path(doc_key))
                comments = review_dir(doc_key) / "review_comments.json"
                revision = str(comments.stat().st_mtime_ns) if comments.exists() else "0"
                self._send_json({"doc": doc_key, "mtime": mtime, "page_count": n_pages, "pages": pages,
                                 "revision": revision, "live": bool(self.live or SHARING.details()),
                                 "source": source.name if source else None})
            except Exception as e:
                self._send_json({"error": str(e)}, HTTPStatus.NOT_FOUND)
            return

        if path == "/api/text":
            try:
                version = float(qs["v"][0])
                if self.live and version != get_pdf_path(doc_key).stat().st_mtime:
                    self._send_json({"error": "PDF changed"}, HTTPStatus.CONFLICT)
                    return
                build = get_build_index(doc_key, version)
                if not build:
                    self._send_json({"error": "PDF changed"}, HTTPStatus.CONFLICT)
                    return
                self._send_json(build["lines"])
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/page":
            page_num = int(qs.get("page", ["1"])[0])
            dpi = int(qs.get("dpi", ["168"])[0])
            try:
                data, _ = render_page_png(doc_key, page_num, dpi=dpi)
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            except Exception as e:
                self._send_json({"error": str(e)}, HTTPStatus.NOT_FOUND)
            return

        if path.startswith("/api/snap/"):
            cid = path[len("/api/snap/"):]
            sp = review_dir(doc_key) / "snaps" / f"{Path(cid).name}.png"
            if not sp.exists():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            data = sp.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/quote":
            page_num = int(qs.get("page", ["1"])[0])
            x = float(qs.get("x", ["0"])[0])
            y = float(qs.get("y", ["0"])[0])
            w = float(qs.get("w", ["0"])[0])
            h = float(qs.get("h", ["0"])[0])
            try:
                quote = extract_quote(doc_key, page_num, x, y, w, h)
                self._send_json({"quote": quote})
            except Exception as e:
                self._send_json({"quote": "", "error": str(e)})
            return

        if path == "/api/comments":
            with _LOCK:
                raw_comments = load_comments(doc_key)
            enriched = [resolve_anchor(c) for c in raw_comments]
            self._send_json(enriched)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        doc_key = self.doc_key

        if path == "/api/ai/propose":
            try:
                self._send_json(propose(doc_key, self._read_json()))
            except (ValueError, OSError, RuntimeError) as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        if path.startswith("/api/tailscale/"):
            payload = self._read_json()
            try:
                if path == "/api/tailscale/status":
                    active = self.live.details() if self.live else SHARING.details()
                    if not active:
                        tailscale.identity()
                    self._send_json({"session": active})
                elif path == "/api/tailscale/start":
                    if payload.get("mode") not in ("personal", "friend"):
                        raise ValueError("共有方法を選んでください。")
                    guest = payload.get("login", "").strip() if payload["mode"] == "friend" else ""
                    if payload["mode"] == "friend" and not guest:
                        raise ValueError("共有する相手を指定してください。")
                    self._send_json(SHARING.start(ReviewHandler, doc_key, guest, payload["minutes"]))
                elif path == "/api/tailscale/duration":
                    self._send_json(SHARING.set_duration(payload["minutes"], self.live))
                elif path == "/api/tailscale/stop":
                    SHARING.stop(self.live)
                    self._send_json({"stopped": True})
                elif path == "/api/tailscale/targets":
                    self._send_json(tailscale.targets())
                elif path == "/api/tailscale/send":
                    pdf = export_review(doc_key, payload["scope"], payload["mtime"])
                    filename = tailscale.send_pdf(payload["device"], doc_key, pdf)
                    self._send_json({"filename": filename})
                else:
                    self.send_error(HTTPStatus.NOT_FOUND)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        if path in ("/api/import", "/api/source"):
            try:
                files = inputs.read_upload(self)
                with _IMPORT_LOCK:
                    if path == "/api/source":
                        if "source" not in files:
                            raise ValueError("元ファイルを選択してください。")
                        inputs.attach_source(get_pdf_path(doc_key), *files["source"])
                    else:
                        pdf = inputs.import_file(files, AVAILABLE_PDFS)
                        with _PDF_LOCK, fitz.open(pdf) as doc:
                            if not doc.is_pdf or doc.needs_pass or not len(doc):
                                raise ValueError("パスワードのないPDFを選択してください。")
                        (pdf.parent / "ready").touch()
                        doc_key = pdf.name
                        AVAILABLE_PDFS[doc_key] = pdf
                self._send_json({"doc": doc_key})
            except subprocess.TimeoutExpired:
                self._send_json({"error": "変換がタイムアウトしました。PDFと元ファイルの組で開いてください。"}, 408)
            except (OSError, RuntimeError, ValueError) as exc:
                self._send_json({"error": str(exc)}, 400)
            return

        if path == "/api/share":
            payload = self._read_json()
            try:
                pdf = export_review(doc_key, payload["scope"], payload["mtime"])
            except (ValueError, KeyError, OSError, RuntimeError) as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Disposition", 'attachment; filename="review.pdf"')
            self.send_header("Content-Length", str(len(pdf)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(pdf)
            return

        if path == "/api/comments/resolve":
            try:
                self._send_json(resolve_selected(doc_key, self._read_json()))
            except (ValueError, TypeError) as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
            return

        if path == "/api/comments/resolve-all":
            with _LOCK:
                comments = load_comments(doc_key)
                count = 0
                for c in comments:
                    if (c["doc"] == doc_key) and not c.get("resolved") and not c.get("positive"):
                        c["resolved"] = True
                        count += 1
                save_comments(doc_key, comments)
            self._send_json({"resolved": count})
            return

        if path == "/api/comments/resolve-stale":
            with _LOCK:
                comments = load_comments(doc_key)
                count = 0
                for c in comments:
                    if (c["doc"] == doc_key) and not c.get("resolved") and not c.get("positive"):
                        if resolve_anchor(c).get("anchor_status") == "stale":
                            c["resolved"] = True
                            count += 1
                save_comments(doc_key, comments)
            self._send_json({"resolved": count})
            return

        if path == "/api/comments":
            payload = self._read_json()
            try:
                cur_mtime, _, _ = get_doc_meta(doc_key)
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            if payload.get("pdf_mtime") != cur_mtime:
                self._send_json({"error": "PDF changed"}, HTTPStatus.CONFLICT)
                return
            cid = uuid.uuid4().hex[:10]
            page = int(payload.get("page", 1))
            x, y = float(payload.get("x", 0.5)), float(payload.get("y", 0.5))
            w, h = float(payload.get("w", 0.0)), float(payload.get("h", 0.0))
            selection = payload.get("selection")
            if selection is not None:
                build = get_build_index(doc_key, cur_mtime)
                lo, hi = build["page_char_ranges"].get(page, (0, 0))
                start, end = selection
                if not (lo <= start < end <= hi):
                    self._send_json({"error": "Invalid selection"}, HTTPStatus.BAD_REQUEST)
                    return
                _, rects, _ = _span_to_rects(build, start, end)
                text = build["full_text"]
                anchor_info = {
                    "anchor_mode": "span", "char_start": start, "char_end": end,
                    "context_before": text[max(0, start - 28):start], "context_after": text[end:end + 28],
                    "selection_rects": rects,
                }
            else:
                anchor_info = capture_char_anchor(doc_key, page, x, y, w, h)
            save_context_snap(cid, doc_key, page, x, y, w, h)
            with _LOCK:
                comments = load_comments(doc_key)
                next_num = max((c.get("number", 0) for c in comments), default=0) + 1
                item = {
                    "id": cid,
                    "number": next_num,
                    "doc": doc_key,
                    "pdf_mtime": cur_mtime,
                    "page": page,
                    "x": x, "y": y, "w": w, "h": h,
                    "quote": str(payload.get("quote", "")),
                    "text": str(payload.get("text", "")),
                    "guest": self.guest,
                    "positive": payload.get("positive") is True,
                    "resolved": False,
                    "created_at": datetime.now().isoformat(timespec="seconds"),
                    "replies": [],
                    **anchor_info,
                }
                comments.append(item)
                save_comments(doc_key, comments)
            self._send_json(resolve_anchor(item), HTTPStatus.CREATED)
            return

        if path.startswith("/api/comments/") and path.endswith("/reply"):
            cid = path[len("/api/comments/"):-len("/reply")]
            payload = self._read_json()
            with _LOCK:
                comments = load_comments(doc_key)
                target = next((c for c in comments if c["id"] == cid), None)
                if not target:
                    self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
                    return
                target.setdefault("replies", []).append({
                    "id": uuid.uuid4().hex[:8],
                    "guest": self.guest,
                    "text": str(payload.get("text", "")),
                    "created_at": datetime.now().isoformat(timespec="seconds"),
                })
                save_comments(doc_key, comments)
            self._send_json(resolve_anchor(target))
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_PATCH(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        doc_key = self.doc_key
        if path.startswith("/api/comments/"):
            cid = path[len("/api/comments/"):]
            payload = self._read_json()
            with _LOCK:
                comments = load_comments(doc_key)
                target = next((c for c in comments if c["id"] == cid), None)
                if not target:
                    self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
                    return
                if "resolved" in payload and not target.get("positive"):
                    target["resolved"] = bool(payload["resolved"])
                if "text" in payload:
                    item = target
                    if "reply_id" in payload:
                        item = next((r for r in target["replies"] if r["id"] == payload["reply_id"]), None)
                    if item is None:
                        self._send_json({"error": "Reply not found"}, HTTPStatus.NOT_FOUND)
                        return
                    text = payload["text"]
                    if not isinstance(text, str) or not text.strip():
                        self._send_json({"error": "Empty comment"}, HTTPStatus.BAD_REQUEST)
                        return
                    if "original" in payload and item["text"] != payload["original"]:
                        self._send_json({"error": "Comment changed"}, HTTPStatus.CONFLICT)
                        return
                    if item is target and "positive" in payload:
                        item["positive"] = payload["positive"] is True
                        if item["positive"]:
                            item["resolved"] = False
                    item["text"] = text.strip()
                    item["edited_at"] = datetime.now().isoformat(timespec="seconds")
                save_comments(doc_key, comments)
            self._send_json(resolve_anchor(target))
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        doc_key = self.doc_key
        if path.startswith("/api/comments/"):
            cid = path[len("/api/comments/"):]
            with _LOCK:
                comments = load_comments(doc_key)
                new_comments = [c for c in comments if c["id"] != cid]
                if len(new_comments) == len(comments):
                    self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
                    return
                save_comments(doc_key, new_comments)
            self._send_json({"deleted": cid})
            return
        self.send_error(HTTPStatus.NOT_FOUND)


def main():
    ap = argparse.ArgumentParser(description="PDFをブラウザでレビューします。")
    ap.add_argument("files", nargs="*", type=Path, help="PDF、TeX、PPTXを開きます")
    ap.add_argument("--source", type=Path, help="指定したPDFに対応するTeXまたはPPTX")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "0")))
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    if args.source and (len(args.files) != 1 or args.files[0].suffix.lower() != ".pdf"
                        or not args.source.is_file() or args.source.suffix.lower() not in inputs.SOURCE_TYPES):
        ap.error("--source はPDF 1件と、その元のTeXまたはPPTXを指定してください。")
    files = args.files or sorted(p for p in Path.cwd().iterdir()
                                 if p.is_file() and p.suffix.lower() == ".pdf" and not p.name.startswith("."))
    for path in files:
        if not path.is_file() or path.suffix.lower() not in inputs.INPUT_TYPES:
            ap.error(f"PDF、TeX、PPTXを指定してください。{path}")
        source = args.source
        if path.suffix.lower() in inputs.SOURCE_TYPES:
            source = path
            path = path.parent / (path.name + ".review") / (path.name + ".pdf")
            try:
                inputs.convert(source, path)
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                ap.error(str(exc))
        if path.name in AVAILABLE_PDFS:
            ap.error(f"同じ名前のPDFがあります。{path.name}")
        if source:
            inputs.attach_source(path, source.name, source.read_bytes())
        AVAILABLE_PDFS[path.name] = path.absolute()
    if not args.files:
        for pdf in inputs.saved_pdfs():
            AVAILABLE_PDFS.setdefault(pdf.name, pdf)
    with ThreadingHTTPServer(("127.0.0.1", args.port), ReviewHandler) as server:
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"Paper Review  {url}  (Ctrl+C で終了)", flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            SHARING.stop()


if __name__ == "__main__":
    main()
