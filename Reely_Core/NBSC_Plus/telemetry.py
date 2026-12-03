#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Closed-loop Guardrail #6 telemetry & accuracy analyzer for NBSC+.

Pure stdlib at import time; loads NumPy lazily only when frame-level RGB
reference comparisons are requested.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from typing import Any, Dict, List, Optional, Tuple

from .event_hooks import (
    CONCEALED_DROPOUT,
    EventHookEmitter,
    FROZEN_FULL,
    FROZEN_PARTIAL,
    HOOK_SCHEMA_VERSION,
    INTENTIONAL_DROP,
    META_HEADER_AUDIT,
    TAXONOMY_STATES,
    UNCONCEALED_FAULT,
    empty_taxonomy_counts,
)


@dataclass
class EncoderFrameTruth:
    """Ground-truth freeze, ROI grid, and intentional-drop state emitted by an encoder."""

    frame_idx: int
    grid_mode: int
    grid_cols: int
    grid_rows: int
    total_rows: int
    total_cols: int
    frozen_full: bool = False
    frozen_tiles: Tuple[int, ...] = ()
    frozen_rows: Tuple[int, ...] = ()
    frozen_cols: Tuple[int, ...] = ()
    intentional_drops: Tuple[str, ...] = ()


@dataclass
class ChannelDropoutSpan:
    """Recorded burst-dropout sample interval on a simulated or measured tape channel."""

    s0: int
    s1: int
    t_start_sec: float
    duration_ms: float
    depth_db: float = -34.0


@dataclass
class DecoderFrameState:
    """Per-field/frame state emitted by a decoder for telemetry auditing."""

    frame_idx: int
    field_idx: int
    f_start_abs: int
    f_end_abs: int
    rows_transmitted: Tuple[int, ...] = ()
    dropped_rows_concealed: Tuple[int, ...] = ()
    header_crc_ok: bool = False
    decoded_grid_mode: int = 0
    intentional_drops: Tuple[str, ...] = ()


@dataclass
class FrameAuditRecord:
    """Audited per-frame attribution record produced by `TelemetryEngine`."""

    frame_idx: int
    field_idx: int
    f_start_abs: int
    f_end_abs: int
    encoder_grid_mode: Optional[int]
    decoded_grid_mode: int
    header_crc_ok: bool
    header_mismatch: bool
    frozen_full: bool
    frozen_tiles: Tuple[int, ...]
    frozen_rows: Tuple[int, ...]
    frozen_cols: Tuple[int, ...]
    rows_transmitted: Tuple[int, ...]
    concealed_rows: Tuple[int, ...]
    unconcealed_fault_rows: Tuple[int, ...]
    failed_concealment_rows: Tuple[int, ...]
    injected_overlap_rows: Tuple[int, ...]
    hit_by_injected_dropout: bool
    intentional_drops: Tuple[str, ...]
    row_channel_acc_pct: float
    row_effective_acc_pct: float


@dataclass
class _RunAccumulator:
    scene: str
    run_tag: str
    encoder_truth: Dict[int, EncoderFrameTruth] = field(default_factory=dict)
    dropouts: List[ChannelDropoutSpan] = field(default_factory=list)
    frame_audits: List[FrameAuditRecord] = field(default_factory=list)
    taxonomy_events: Dict[str, int] = field(default_factory=empty_taxonomy_counts)
    taxonomy_units: Dict[str, int] = field(default_factory=empty_taxonomy_counts)
    total_rows_expected: int = 0
    total_tiles_expected: int = 0
    total_frozen_tiles_units: int = 0
    total_frozen_rows_units: int = 0
    total_frozen_cols_units: int = 0
    header_checks: int = 0
    header_crc_passes: int = 0
    header_mismatches: int = 0
    frames_hit_by_dropout: int = 0
    frames_clean_raw: int = 0
    frames_clean_effective: int = 0
    row_concealed_total: int = 0
    row_unconcealed_total: int = 0
    row_failed_conceal_total: int = 0
    tile_faults_effective: int = 0


def _detect_unconcealed_and_failed_rows(
    frame_rgb: Optional[Any],
    clean_ref_rgb: Optional[Any],
    rows_transmitted: Tuple[int, ...],
    concealed_rows: Tuple[int, ...],
    has_active_fault_overlap: bool,
) -> Tuple[Tuple[int, ...], Tuple[int, ...]]:
    """Compare decoded RGB rows against a clean-channel reference frame for fault rows."""
    if frame_rgb is None or clean_ref_rgb is None:
        return (), ()
    import numpy as np  # lazy load to keep module pure-stdlib at import time

    fr = np.asarray(frame_rgb)
    ref = np.asarray(clean_ref_rgb)
    if fr.shape != ref.shape:
        return (), ()

    h = int(fr.shape[0])
    tx_set = set(rows_transmitted)
    con_set = set(concealed_rows)
    diff = np.abs(fr.astype(np.float64) - ref.astype(np.float64))
    unconcealed: List[int] = []
    failed_con: List[int] = []

    for r in sorted(tx_set):
        if r < 0 or r >= h:
            continue
        r_diff = diff[r]
        mae = float(np.mean(r_diff))
        p95 = float(np.percentile(r_diff, 95.0))
        if r in con_set:
            if mae > 22.0:
                failed_con.append(r)
        elif has_active_fault_overlap:
            if mae > 10.0 or p95 > 24.0:
                unconcealed.append(r)
    return tuple(unconcealed), tuple(failed_con)


def _estimate_injected_row_overlap(
    dec_state: DecoderFrameState,
    dropouts: List[ChannelDropoutSpan],
    total_rows_h: int,
) -> Tuple[bool, Tuple[int, ...]]:
    """Map overlapping injected `[s0, s1]` sample spans onto transmitted scanline rows."""
    f0 = int(dec_state.f_start_abs)
    f1 = int(dec_state.f_end_abs)
    if f1 <= f0 or not dec_state.rows_transmitted or not dropouts:
        return False, ()
    span_len = float(f1 - f0)
    rows_tx = list(dec_state.rows_transmitted)
    n_tx = len(rows_tx)
    hit = False
    hit_rows: List[int] = []
    for sp in dropouts:
        ov0 = max(f0, int(sp.s0))
        ov1 = min(f1, int(sp.s1))
        if ov1 <= ov0:
            continue
        hit = True
        frac0 = max(0.0, min(1.0, float(ov0 - f0) / span_len))
        frac1 = max(0.0, min(1.0, float(ov1 - f0) / span_len))
        i0 = max(0, min(n_tx - 1, int(frac0 * n_tx)))
        i1 = max(i0, min(n_tx - 1, int(frac1 * n_tx)))
        for k in range(i0, i1 + 1):
            r_id = rows_tx[k]
            if r_id not in hit_rows and 0 <= r_id < max(1, total_rows_h):
                hit_rows.append(r_id)
    return hit, tuple(sorted(hit_rows))


class TelemetryEngine:
    """Closed-loop Guardrail #6 telemetry & accuracy analyzer."""

    def __init__(self, hook_logger: Optional[EventHookEmitter] = None) -> None:
        self.hook_logger = hook_logger
        self._runs: Dict[Tuple[str, str], _RunAccumulator] = {}

    def _get_run(self, scene: str, run_tag: str) -> _RunAccumulator:
        key = (str(scene), str(run_tag))
        acc = self._runs.get(key)
        if acc is None:
            acc = _RunAccumulator(scene=str(scene), run_tag=str(run_tag))
            self._runs[key] = acc
        return acc

    def record_encoder_truth(self, scene: str, run_tag: str, truth: EncoderFrameTruth) -> None:
        """Record ground-truth encoder freeze/ROI/drop state for a frame."""
        acc = self._get_run(scene, run_tag)
        acc.encoder_truth[int(truth.frame_idx)] = truth
        if truth.frozen_full:
            acc.taxonomy_events[FROZEN_FULL] += 1
            acc.taxonomy_units[FROZEN_FULL] += 1
            if self.hook_logger is not None:
                self.hook_logger.emit(
                    FROZEN_FULL,
                    source="telemetry_encoder",
                    scene=scene,
                    run_tag=run_tag,
                    frame_idx=truth.frame_idx,
                    region="frame",
                    count=1,
                    detail={"grid_mode": int(truth.grid_mode)},
                )
        elif truth.frozen_tiles or truth.frozen_rows or truth.frozen_cols:
            acc.taxonomy_events[FROZEN_PARTIAL] += 1
            n_units = max(len(truth.frozen_tiles), len(truth.frozen_rows), len(truth.frozen_cols), 1)
            acc.taxonomy_units[FROZEN_PARTIAL] += n_units
            acc.total_frozen_tiles_units += len(truth.frozen_tiles)
            acc.total_frozen_rows_units += len(truth.frozen_rows)
            acc.total_frozen_cols_units += len(truth.frozen_cols)
            if self.hook_logger is not None:
                self.hook_logger.emit(
                    FROZEN_PARTIAL,
                    source="telemetry_encoder",
                    scene=scene,
                    run_tag=run_tag,
                    frame_idx=truth.frame_idx,
                    region="tile",
                    indices=truth.frozen_tiles or truth.frozen_rows or truth.frozen_cols,
                    count=n_units,
                    detail={
                        "grid_mode": int(truth.grid_mode),
                        "n_frozen_tiles": len(truth.frozen_tiles),
                        "n_frozen_rows": len(truth.frozen_rows),
                        "n_frozen_cols": len(truth.frozen_cols),
                    },
                )
        if truth.intentional_drops:
            n_d = len(truth.intentional_drops)
            acc.taxonomy_events[INTENTIONAL_DROP] += 1
            acc.taxonomy_units[INTENTIONAL_DROP] += n_d
            if self.hook_logger is not None:
                self.hook_logger.emit(
                    INTENTIONAL_DROP,
                    source="telemetry_encoder",
                    scene=scene,
                    run_tag=run_tag,
                    frame_idx=truth.frame_idx,
                    region="encoder_pass",
                    count=n_d,
                    detail={"reasons": list(truth.intentional_drops)},
                )

    def record_channel_dropout(self, scene: str, run_tag: str, span: ChannelDropoutSpan) -> None:
        """Register an injected or observed channel burst-dropout interval."""
        acc = self._get_run(scene, run_tag)
        acc.dropouts.append(span)

    def record_decoder_frame(
        self,
        scene: str,
        run_tag: str,
        dec_state: DecoderFrameState,
        *,
        frame_rgb: Optional[Any] = None,
        clean_ref_rgb: Optional[Any] = None,
        throttle_matched_ref_rgb: Optional[Any] = None,
        speed_comp_factor: float = 1.0,
    ) -> FrameAuditRecord:
        """Audit one decoded frame against encoder truth, channel dropouts, and clean reference."""
        acc = self._get_run(scene, run_tag)
        truth = acc.encoder_truth.get(int(dec_state.frame_idx))
        total_rows_h = (
            truth.total_rows
            if truth is not None
            else (
                int(frame_rgb.shape[0])
                if frame_rgb is not None
                else max(1, len(dec_state.rows_transmitted) * 2)
            )
        )
        n_tiles_frame = (truth.grid_cols * truth.grid_rows) if truth is not None else 48
        rows_tx_cnt = max(1, len(dec_state.rows_transmitted) if dec_state.rows_transmitted else total_rows_h)

        adj_state = DecoderFrameState(
            frame_idx=dec_state.frame_idx,
            field_idx=dec_state.field_idx,
            f_start_abs=int(round(dec_state.f_start_abs * speed_comp_factor)),
            f_end_abs=int(round(dec_state.f_end_abs * speed_comp_factor)),
            rows_transmitted=dec_state.rows_transmitted,
            dropped_rows_concealed=dec_state.dropped_rows_concealed,
            header_crc_ok=dec_state.header_crc_ok,
            decoded_grid_mode=dec_state.decoded_grid_mode,
            intentional_drops=dec_state.intentional_drops,
        )
        hit_inj, inj_rows = _estimate_injected_row_overlap(adj_state, acc.dropouts, total_rows_h)
        if hit_inj:
            acc.frames_hit_by_dropout += 1

        concealed = tuple(sorted(set(int(r) for r in dec_state.dropped_rows_concealed)))
        effective_ref = throttle_matched_ref_rgb if throttle_matched_ref_rgb is not None else clean_ref_rgb
        unconcealed, failed_con = _detect_unconcealed_and_failed_rows(
            frame_rgb,
            effective_ref,
            dec_state.rows_transmitted,
            concealed,
            hit_inj,
        )

        if concealed:
            acc.taxonomy_events[CONCEALED_DROPOUT] += 1
            acc.taxonomy_units[CONCEALED_DROPOUT] += len(concealed)
            acc.row_concealed_total += len(concealed)
            if self.hook_logger is not None:
                self.hook_logger.emit(
                    CONCEALED_DROPOUT,
                    source="telemetry_decoder",
                    scene=scene,
                    run_tag=run_tag,
                    frame_idx=dec_state.frame_idx,
                    region="row",
                    indices=concealed,
                    count=len(concealed),
                    detail={"field_idx": dec_state.field_idx, "hit_by_injected_dropout": hit_inj},
                )

        all_visible_fault_rows = tuple(sorted(set(unconcealed) | set(failed_con)))
        if all_visible_fault_rows:
            acc.taxonomy_events[UNCONCEALED_FAULT] += 1
            acc.taxonomy_units[UNCONCEALED_FAULT] += len(all_visible_fault_rows)
            acc.row_unconcealed_total += len(unconcealed)
            acc.row_failed_conceal_total += len(failed_con)
            if self.hook_logger is not None:
                self.hook_logger.emit(
                    UNCONCEALED_FAULT,
                    source="telemetry_decoder",
                    scene=scene,
                    run_tag=run_tag,
                    frame_idx=dec_state.frame_idx,
                    region="row",
                    indices=all_visible_fault_rows,
                    count=len(all_visible_fault_rows),
                    detail={"unconcealed": list(unconcealed), "failed_concealment": list(failed_con)},
                )

        if dec_state.intentional_drops:
            n_d = len(dec_state.intentional_drops)
            acc.taxonomy_events[INTENTIONAL_DROP] += 1
            acc.taxonomy_units[INTENTIONAL_DROP] += n_d
            if self.hook_logger is not None:
                self.hook_logger.emit(
                    INTENTIONAL_DROP,
                    source="telemetry_decoder",
                    scene=scene,
                    run_tag=run_tag,
                    frame_idx=dec_state.frame_idx,
                    region="decoder_pass",
                    count=n_d,
                    detail={"reasons": list(dec_state.intentional_drops)},
                )

        acc.header_checks += 1
        if dec_state.header_crc_ok:
            acc.header_crc_passes += 1
        hdr_mismatch = bool(
            truth is not None
            and ((not dec_state.header_crc_ok) or (int(dec_state.decoded_grid_mode) != int(truth.grid_mode)))
        )
        if hdr_mismatch:
            acc.header_mismatches += 1
        if self.hook_logger is not None:
            self.hook_logger.emit(
                META_HEADER_AUDIT,
                source="telemetry_decoder",
                scene=scene,
                run_tag=run_tag,
                frame_idx=dec_state.frame_idx,
                region="preframe_header",
                count=1,
                detail={
                    "header_crc_ok": bool(dec_state.header_crc_ok),
                    "expected_grid_mode": None if truth is None else int(truth.grid_mode),
                    "decoded_grid_mode": int(dec_state.decoded_grid_mode),
                    "header_mismatch": hdr_mismatch,
                },
            )

        raw_bad_rows = len(set(concealed) | set(unconcealed))
        eff_bad_rows = len(all_visible_fault_rows)
        row_raw_acc = 100.0 * max(0, rows_tx_cnt - raw_bad_rows) / float(rows_tx_cnt)
        row_eff_acc = 100.0 * max(0, rows_tx_cnt - eff_bad_rows) / float(rows_tx_cnt)

        acc.total_rows_expected += rows_tx_cnt
        acc.total_tiles_expected += n_tiles_frame
        if eff_bad_rows > 0:
            est_bad_tiles = max(1, int(round(n_tiles_frame * eff_bad_rows / float(rows_tx_cnt))))
            acc.tile_faults_effective += min(n_tiles_frame, est_bad_tiles)
        if raw_bad_rows == 0:
            acc.frames_clean_raw += 1
        if eff_bad_rows == 0:
            acc.frames_clean_effective += 1

        rec = FrameAuditRecord(
            frame_idx=int(dec_state.frame_idx),
            field_idx=int(dec_state.field_idx),
            f_start_abs=int(dec_state.f_start_abs),
            f_end_abs=int(dec_state.f_end_abs),
            encoder_grid_mode=None if truth is None else int(truth.grid_mode),
            decoded_grid_mode=int(dec_state.decoded_grid_mode),
            header_crc_ok=bool(dec_state.header_crc_ok),
            header_mismatch=hdr_mismatch,
            frozen_full=bool(truth.frozen_full) if truth is not None else False,
            frozen_tiles=truth.frozen_tiles if truth is not None else (),
            frozen_rows=truth.frozen_rows if truth is not None else (),
            frozen_cols=truth.frozen_cols if truth is not None else (),
            rows_transmitted=dec_state.rows_transmitted,
            concealed_rows=concealed,
            unconcealed_fault_rows=unconcealed,
            failed_concealment_rows=failed_con,
            injected_overlap_rows=inj_rows,
            hit_by_injected_dropout=hit_inj,
            intentional_drops=tuple(dec_state.intentional_drops),
            row_channel_acc_pct=round(row_raw_acc, 2),
            row_effective_acc_pct=round(row_eff_acc, 2),
        )
        acc.frame_audits.append(rec)
        return rec

    def _summarize_run(self, acc: _RunAccumulator) -> Dict[str, Any]:
        n_frames = max(1, len(acc.frame_audits))
        tot_rows = max(1, acc.total_rows_expected)
        tot_tiles = max(1, acc.total_tiles_expected)
        raw_bad_rows = acc.row_concealed_total + acc.row_unconcealed_total
        eff_bad_rows = acc.row_unconcealed_total + acc.row_failed_conceal_total

        chan_row_acc = 100.0 * max(0, tot_rows - raw_bad_rows) / float(tot_rows)
        eff_row_acc = 100.0 * max(0, tot_rows - eff_bad_rows) / float(tot_rows)
        chan_frame_acc = 100.0 * float(acc.frames_clean_raw) / float(n_frames)
        eff_frame_acc = 100.0 * float(acc.frames_clean_effective) / float(n_frames)
        eff_tile_acc = 100.0 * max(0, tot_tiles - acc.tile_faults_effective) / float(tot_tiles)
        hdr_crc_pct = 100.0 * float(acc.header_crc_passes) / float(max(1, acc.header_checks))

        return {
            "scene": acc.scene,
            "run_tag": acc.run_tag,
            "frames_audited": len(acc.frame_audits),
            "rows_transmitted_total": acc.total_rows_expected,
            "accuracy": {
                "channel_raw_row_pct": round(chan_row_acc, 2),
                "effective_concealed_row_pct": round(eff_row_acc, 2),
                "channel_raw_frame_pct": round(chan_frame_acc, 2),
                "effective_concealed_frame_pct": round(eff_frame_acc, 2),
                "effective_tile_pct": round(eff_tile_acc, 2),
                "header_crc_pass_pct": round(hdr_crc_pct, 2),
            },
            "taxonomy_event_counts": dict(acc.taxonomy_events),
            "taxonomy_unit_counts": dict(acc.taxonomy_units),
            "frozen_partial_breakdown": {
                "tiles": acc.total_frozen_tiles_units,
                "rows": acc.total_frozen_rows_units,
                "cols": acc.total_frozen_cols_units,
            },
            "root_cause_audit": {
                "injected_dropouts": len(acc.dropouts),
                "frames_hit_by_injected_dropout": acc.frames_hit_by_dropout,
                "concealed_rows_total": acc.row_concealed_total,
                "unconcealed_fault_rows_total": acc.row_unconcealed_total,
                "failed_concealment_rows_total": acc.row_failed_conceal_total,
                "header_crc_failures": acc.header_checks - acc.header_crc_passes,
                "header_mode_mismatches": acc.header_mismatches,
            },
            "hit_frame_indices": [fa.frame_idx for fa in acc.frame_audits if fa.hit_by_injected_dropout],
            "concealed_frame_indices": [fa.frame_idx for fa in acc.frame_audits if fa.concealed_rows],
            "unconcealed_frame_indices": [
                fa.frame_idx
                for fa in acc.frame_audits
                if (fa.unconcealed_fault_rows or fa.failed_concealment_rows)
            ],
        }

    def summarize(self) -> Dict[str, Any]:
        """Compute aggregate and per-run Guardrail #6 metrics."""
        runs_out: Dict[str, Any] = {}
        agg_events = empty_taxonomy_counts()
        agg_units = empty_taxonomy_counts()
        tot_rows = 0
        raw_bad = 0
        eff_bad = 0
        hdr_checks = 0
        hdr_passes = 0
        frames_tot = 0
        frames_raw_clean = 0
        frames_eff_clean = 0

        for (sc, tag), acc in self._runs.items():
            runs_out[f"{sc}::{tag}"] = self._summarize_run(acc)
            for st in TAXONOMY_STATES:
                agg_events[st] += acc.taxonomy_events[st]
                agg_units[st] += acc.taxonomy_units[st]
            tot_rows += acc.total_rows_expected
            raw_bad += acc.row_concealed_total + acc.row_unconcealed_total
            eff_bad += acc.row_unconcealed_total + acc.row_failed_conceal_total
            hdr_checks += acc.header_checks
            hdr_passes += acc.header_crc_passes
            frames_tot += len(acc.frame_audits)
            frames_raw_clean += acc.frames_clean_raw
            frames_eff_clean += acc.frames_clean_effective

        return {
            "schema_version": HOOK_SCHEMA_VERSION,
            "aggregate": {
                "frames_audited": frames_tot,
                "rows_transmitted_total": tot_rows,
                "channel_raw_row_pct": round(100.0 * max(0, tot_rows - raw_bad) / float(max(1, tot_rows)), 2),
                "effective_concealed_row_pct": round(100.0 * max(0, tot_rows - eff_bad) / float(max(1, tot_rows)), 2),
                "channel_raw_frame_pct": round(100.0 * float(frames_raw_clean) / float(max(1, frames_tot)), 2),
                "effective_concealed_frame_pct": round(100.0 * float(frames_eff_clean) / float(max(1, frames_tot)), 2),
                "header_crc_pass_pct": round(100.0 * float(hdr_passes) / float(max(1, hdr_checks)), 2),
                "taxonomy_event_counts": agg_events,
                "taxonomy_unit_counts": agg_units,
            },
            "runs": runs_out,
        }

    def get_run_frame_audits(self, scene: str, run_tag: str) -> List[FrameAuditRecord]:
        """Return recorded frame audits for a specific `(scene, run_tag)` run."""
        acc = self._runs.get((str(scene), str(run_tag)))
        return list(acc.frame_audits) if acc is not None else []

    def write_json(self, path: str) -> Dict[str, Any]:
        """Serialize `summarize()` JSON report to disk and return the dictionary."""
        data = self.summarize()
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fp:
            json.dump(data, fp, indent=2)
        return data
