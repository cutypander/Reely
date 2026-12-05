#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
nbsc_encoding_graphs.py - Managed Opt-In Movie Mode v2 Encoding Graph Archival
=============================================================================
Pure stdlib at import time (lazy PIL/NumPy import inside `render_timeline_graph`).
Provides:
  - Paired `.png` + `.jsonl` export under `Reely_Core/Data_Archival/Encoding Graphs`
  - Auto-recreation of the archival directory if deleted
  - High-water / low-water paired auto-trim (`max_runs=40`, `trim_batch=5`) that
    strictly only removes `nbsc_v2_graph_*` files and leaves manually renamed
    reference graphs untouched.
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Dict, List, Optional, Sequence

from Reely_Core.core.paths import ENCODING_GRAPHS_DIR

MANAGED_GRAPH_PREFIX: str = "nbsc_v2_graph_"
MANAGED_GRAPH_EXTS: tuple[str, ...] = (".png", ".jsonl")
DEFAULT_MAX_MANAGED_RUNS: int = 40
DEFAULT_TRIM_BATCH: int = 5


def _sanitize_slug(name: str, max_len: int = 40) -> str:
    """Normalize a clip or profile string into a safe ASCII filename slug."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(name or "").strip()).strip("_-")
    if not cleaned:
        cleaned = "clip"
    return cleaned[:max_len]


def list_managed_encoding_graph_runs(graphs_dir: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    List managed `nbsc_v2_graph_*` paired runs in `graphs_dir`, sorted oldest-first.

    Files not starting with `MANAGED_GRAPH_PREFIX` or outside `.png`/`.jsonl` are ignored.
    """
    target_dir = graphs_dir or ENCODING_GRAPHS_DIR
    if not os.path.isdir(target_dir):
        return []

    grouped: Dict[str, Dict[str, Any]] = {}
    for entry in os.scandir(target_dir):
        if not entry.is_file():
            continue
        fname = entry.name
        if not fname.startswith(MANAGED_GRAPH_PREFIX):
            continue
        stem, ext = os.path.splitext(fname)
        ext_low = ext.lower()
        if ext_low not in MANAGED_GRAPH_EXTS:
            continue
        try:
            mtime = float(entry.stat().st_mtime)
        except OSError:
            mtime = 0.0
        rec = grouped.setdefault(
            stem,
            {"stem": stem, "min_mtime": mtime, "files": []},
        )
        rec["files"].append(entry.path)
        if mtime < rec["min_mtime"]:
            rec["min_mtime"] = mtime

    runs = list(grouped.values())
    runs.sort(key=lambda r: (float(r["min_mtime"]), str(r["stem"])))
    return runs


def trim_managed_encoding_graphs(
    graphs_dir: Optional[str] = None,
    *,
    max_runs: int = DEFAULT_MAX_MANAGED_RUNS,
    trim_batch: int = DEFAULT_TRIM_BATCH,
) -> Dict[str, Any]:
    """
    Trim oldest paired `nbsc_v2_graph_*` runs when count reaches `max_runs`.

    Deletes `.png` and `.jsonl` pairs together as one atomic unit and never touches
    manually renamed or non-managed files.
    """
    target_dir = graphs_dir or ENCODING_GRAPHS_DIR
    runs = list_managed_encoding_graph_runs(target_dir)
    n_runs = len(runs)
    hi = max(1, int(max_runs))
    batch = max(1, int(trim_batch))
    if n_runs < hi:
        return {
            "trimmed_runs": 0,
            "remaining_runs": n_runs,
            "deleted_files": [],
        }

    target_lo = max(0, hi - batch)
    n_drop = min(n_runs, max(batch, n_runs - target_lo))
    deleted_files: List[str] = []
    trimmed_runs = 0
    for rec in runs[:n_drop]:
        trimmed_runs += 1
        for fpath in rec.get("files", []):
            try:
                if os.path.isfile(fpath):
                    os.remove(fpath)
                    deleted_files.append(fpath)
            except OSError:
                pass
    return {
        "trimmed_runs": trimmed_runs,
        "remaining_runs": max(0, n_runs - trimmed_runs),
        "deleted_files": deleted_files,
    }


def save_managed_encoding_graph(
    timeline_rows: Sequence[Dict[str, Any]],
    clip_name: str,
    profile_name: str,
    *,
    graphs_dir: Optional[str] = None,
    max_runs: int = DEFAULT_MAX_MANAGED_RUNS,
    trim_batch: int = DEFAULT_TRIM_BATCH,
    fixed_overhead_samples: Optional[int] = None,
    nom_line_samples: Optional[int] = None,
    timestamp_str: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Save paired `.jsonl` + 4-track `1800x1000` `.png` timeline graphs into `Encoding Graphs`
    and apply managed paired auto-trimming.
    """
    if not timeline_rows:
        raise ValueError("Cannot save encoding graph: empty timeline_rows")

    target_dir = graphs_dir or ENCODING_GRAPHS_DIR
    os.makedirs(target_dir, exist_ok=True)

    ts = str(timestamp_str or time.strftime("%Y%m%d_%H%M%S"))
    clip_slug = _sanitize_slug(clip_name, max_len=40)
    prof_slug = _sanitize_slug(profile_name, max_len=24)
    base_stem = f"{MANAGED_GRAPH_PREFIX}{ts}_{clip_slug}_{prof_slug}"

    stem = base_stem
    suffix = 1
    while (
        os.path.exists(os.path.join(target_dir, f"{stem}.png"))
        or os.path.exists(os.path.join(target_dir, f"{stem}.jsonl"))
    ):
        stem = f"{base_stem}_{suffix:02d}"
        suffix += 1

    jsonl_path = os.path.join(target_dir, f"{stem}.jsonl")
    png_path = os.path.join(target_dir, f"{stem}.png")

    eff_fixed = fixed_overhead_samples
    eff_nom_line = nom_line_samples
    if eff_fixed is None or eff_nom_line is None:
        from Reely_Core.NBSC_Plus.tape_profiles import get_tape_profile

        cc = get_tape_profile(str(profile_name or "TYPE_I_FERRIC")).codec_cfg
        if eff_fixed is None:
            eff_fixed = int(cc.vs_samples) + int(cc.hdr_samples) + int(cc.hs)
        if eff_nom_line is None:
            eff_nom_line = int(cc.nom_line)

    with open(jsonl_path, "w", encoding="utf-8") as fp:
        for row in timeline_rows:
            rec = dict(row)
            rec.setdefault("profile", str(profile_name))
            rec.setdefault("fixed_overhead_samples", int(eff_fixed))
            rec.setdefault("nom_line_samples", int(eff_nom_line))
            rec.setdefault("header_crc_ok", True)
            rec.setdefault("lol", False)
            rec.setdefault("decode_ms", 0.0)
            rec.setdefault("crt_ms", 0.0)
            fp.write(json.dumps(rec, sort_keys=False) + "\n")

    from Reely_Core.NBSC_Plus.nbsc_movie_v2_lab import render_timeline_graph

    render_res = render_timeline_graph(jsonl_path, png_path)
    trim_res = trim_managed_encoding_graphs(
        target_dir,
        max_runs=max_runs,
        trim_batch=trim_batch,
    )
    return {
        "ok": True,
        "stem": stem,
        "graphs_dir": target_dir,
        "jsonl_path": jsonl_path,
        "png_path": png_path,
        "fields": len(timeline_rows),
        "render": render_res,
        "trim": trim_res,
    }
