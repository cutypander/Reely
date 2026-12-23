#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NBSC+ Movie Mode v2 Phase 2 Stereo Transports (Streaming Encoder & Decoder).

Implements bounded O(1)-RAM stereo transport modes sharing `SketchyActivityAnalyzer`,
18-byte `0xA8` pre-frame headers, independent per-channel TBC tracking, Downvolted CRT
reconstruction, and sample-exact 48 kHz audio lockstep:
  - Mode 4 (`STEREO_PINGPONG`): Alternating L/R full-bandwidth baseband video + baseband audio.
  - Mode 5 (`STEREO_SPLIT_YC`): Ch L baseband luma-only + Ch R FDM audio/header/full-16px chroma.
  - Mode 6 (`STEREO_PARALLEL_LR`): Ch L FDM audio/header/lines + Ch R baseband header/lines.

All NumPy/SciPy dependencies remain lazy-loaded so importing this module stays pure stdlib.
"""

from __future__ import annotations

import math
import os
import time
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple, Union
import wave

from .audio_lookahead import AudioLookaheadConfig, AudioLookaheadProcessor
from .crt_recon import DownvoltedCRTReconstructor
from .event_hooks import EventHookEmitter
from .nbsc_codec import (
    NBSCVideoCodec,
    _FloatBlockQueue,
    _MovieFDMEncoderStream,
    _OverlapSaveBlockFilter,
    _load_nbsc_dsp_backends,
)
from .nbsc_movie_v2 import (
    MOVIE_V2_FIELD_SYNC_HZ,
    PREFRAME_MAGIC_MODESWAP,
    PREFRAME_MAGIC_VLEN,
    AutoThrottleConfig,
    AutoThrottleController,
    SketchyActivityAnalyzer,
    ThrottleDecision,
    _scan_peak_audio_gain,
    apply_vertical_scanline_coring,
    build_interleave_perm,
    build_movie_v2_leader_wave,
    build_movie_v2_stream_header,
    ch_l_fdm_mtf_alpha,
    compute_cdda_sector_pad_samples,
    compute_movie_v2_scrub_slot,
    decode_sketchy_header_wave,
    encode_modeswap_frame_wave,
    encode_sketchy_header_wave,
    equalize_and_core_frozen_cb_hr,
    pack_preframe_header_bytes,
    restore_baseband_mtf_numpy,
    smooth_split8_center_seam,
)
from .nbsc_movie_v2_transport import (
    MODESWAP_PAUSE_SAMPLES_DEFAULT,
    MovieV2TransportSpec,
    TRANSPORT_MONO_AUTO,
    TRANSPORT_MONO_BASE,
    TRANSPORT_MONO_BURST_3_1,
    TRANSPORT_MONO_DIRTY_ROW,
    TRANSPORT_STEREO_AUTO,
    TRANSPORT_STEREO_PARALLEL_LR,
    TRANSPORT_STEREO_PINGPONG,
    TRANSPORT_STEREO_SPLIT_YC,
    compute_tx_row_list,
    get_transport_spec,
    modeswap_header_cfg,
    modeswap_slot_samples,
    resolve_auto_transport,
    safe_interleave_stride,
    select_field_transport_plan,
    split_parallel_rows,
    stereo_baseband_cfg,
    stereo_split_chroma_cfg,
    stereo_slot_samples,
)
from .nbsc_protocol import (
    MOVIE_V2_WEAVE_PROGRESSIVE,
    SAMPLE_RATE,
    NBSCStreamHeader,
    NBSCVideoFrame,
    apply_black_level_chroma_coring_numpy,
    apply_shadow_floor_toe_numpy,
    clamp_scanline_back_porch,
    cubic_interp_1d_numpy,
    dering_scanline_multitap_numpy,
    detrended_phase_smooth,
    estimate_scanline_step_taps,
    hsync_phase_refine,
    measure_porch_pair_stdlib,
)
from .tape_profiles import TapeProfile, get_tape_profile_by_id, profile_with_grid
from .telemetry import DecoderFrameState, EncoderFrameTruth, TelemetryEngine


def _make_sync_templates(np_mod: Any, cfg: Any) -> Tuple[List[Any], Any, Any, Any, Any, Any]:
    t_vs = np_mod.arange(cfg.vs_samples, dtype=np_mod.float64) / float(cfg.sr)
    win_vs = np_mod.ones(cfg.vs_samples, dtype=np_mod.float64)
    if cfg.vs_samples > 16:
        win_vs[:8] = np_mod.linspace(0.2, 1.0, 8)
        win_vs[-8:] = np_mod.linspace(1.0, 0.2, 8)
    vs_waves = [0.78 * np_mod.sin(2.0 * math.pi * f_hz * t_vs) * win_vs for f_hz in MOVIE_V2_FIELD_SYNC_HZ]
    sync_p = np_mod.concatenate([np_mod.full(cfg.hs // 2, -0.92), np_mod.full(cfg.hs - (cfg.hs // 2), +0.92)])
    br_pos = np_mod.full(cfg.porch, -0.55, dtype=np_mod.float64)
    wr_pos = np_mod.full(cfg.porch, +0.55, dtype=np_mod.float64)
    br_neg = np_mod.full(cfg.porch, +0.55, dtype=np_mod.float64)
    wr_neg = np_mod.full(cfg.porch, -0.55, dtype=np_mod.float64)
    return vs_waves, sync_p, br_pos, wr_pos, br_neg, wr_neg


def _encode_stereo_channel_field(
    np_mod: Any,
    it: Dict[str, Any],
    cfg: Any,
    perm: Sequence[int],
    vs_waves: Sequence[Any],
    sync_p: Any,
    br_pos: Any,
    wr_pos: Any,
    br_neg: Any,
    wr_neg: Any,
    tx_rows: Sequence[int],
    *,
    chroma_mode: str,
    include_header: bool,
    band_tx_mask: int,
    interlace_step: int,
    burst_fi: int,
    field_parity: int,
    extra_hdr_bytes: int = 2,
) -> Any:
    """Build baseband scanline field waveform parameterized by `chroma_mode` (`split8`/`luma_only`/`chroma16`)."""
    fi = int(field_parity) % max(1, cfg.interlace)
    Y_tx = it["Y_tx"]
    Cb_16 = it["Cb_16"]
    Cr_16 = it["Cr_16"]
    parts: List[Any] = [vs_waves[fi]]
    if include_header:
        parts.append(
            encode_sketchy_header_wave(
                it["frame_mode"],
                it["cb_phase"],
                it["scene_cut"],
                it["scrub_slot"],
                it["bitmap"],
                cfg,
                weave_flag=int(it.get("weave_flag", 0)),
                band_tx_mask=(band_tx_mask if int(extra_hdr_bytes) >= 2 else None),
                interlace_step=interlace_step,
                burst_fi=burst_fi,
                np_mod=np_mod,
            )
        )

    yx_src = np_mod.arange(cfg.tx_w, dtype=np_mod.float64) if cfg.act_y > 0 else None
    yx_dst = np_mod.linspace(0.0, float(cfg.tx_w - 1), cfg.act_y) if cfg.act_y > 0 else None
    c_len_in = (2 * cfg.cw_half) if chroma_mode == "chroma16" else cfg.cw_half
    cx_src = np_mod.arange(c_len_in, dtype=np_mod.float64) if cfg.act_c > 0 else None
    eff_c_out = (cfg.act_c - 1) if cfg.act_c >= 6 else cfg.act_c
    cx_dst = np_mod.linspace(0.0, float(c_len_in - 1), max(2, eff_c_out)) if cfg.act_c > 0 else None

    for slot_t, line_k in enumerate(perm):
        r_abs = int(tx_rows[line_k])
        is_pos = (slot_t % 2) == 0
        pol = 1.0 if is_pos else -1.0
        parts.extend([sync_p, br_pos if is_pos else br_neg, wr_pos if is_pos else wr_neg])
        if cfg.act_y > 0 and chroma_mode != "chroma16":
            y_s = np_mod.interp(yx_dst, yx_src, Y_tx[r_abs])
            parts.append(pol * (y_s * 1.10 - 0.55))
        if cfg.act_c > 0 and chroma_mode == "luma_only":
            parts.append(np_mod.zeros(cfg.act_c, dtype=np_mod.float64))
        if cfg.act_c > 0 and chroma_mode != "luma_only":
            c_pol = 1.0 if ((r_abs // 8) % 2 == 1) else -1.0
            if chroma_mode == "chroma16":
                c_vec = Cb_16[r_abs] if ((r_abs // 2) % 2 == 0) else Cr_16[r_abs]
            else:
                c_mode = (r_abs // 2) % 4
                if c_mode == 0:
                    c_vec = Cb_16[r_abs, : cfg.cw_half]
                elif c_mode == 1:
                    c_vec = Cb_16[r_abs, cfg.cw_half :]
                elif c_mode == 2:
                    c_vec = Cr_16[r_abs, : cfg.cw_half]
                else:
                    c_vec = Cr_16[r_abs, cfg.cw_half :]
            c_s = np_mod.interp(cx_dst, cx_src, c_vec)
            if cfg.act_c >= 6:
                c_wave = np_mod.empty(cfg.act_c, dtype=np_mod.float64)
                c_wave[:-1] = c_pol * (c_s * 1.10 - 0.55)
                c_wave[-1] = c_wave[-2]
            else:
                c_wave = c_pol * (c_s * 1.10 - 0.55)
                c_wave[-1] = 0.0
            parts.append(c_wave)
    parts.append(sync_p)
    return np_mod.concatenate(parts)


def encode_movie_v2_stereo_stream(
    rgb_frame_iter: Iterable[Any],
    audio_pass1_iter: Optional[Iterable[Any]],
    audio_pass2_iter: Optional[Iterable[Any]],
    out_wav_path: str,
    profile: TapeProfile,
    *,
    weave_pattern: Optional[int] = None,
    transport_mode: Union[int, str, MovieV2TransportSpec] = TRANSPORT_STEREO_PARALLEL_LR,
    worn_deck: bool = False,
    hook_logger: Optional[EventHookEmitter] = None,
    scene: str = "",
    run_tag: str = "",
    collect_truths: bool = False,
    collect_timeline: bool = False,
    progress_cb: Optional[Callable[[int], None]] = None,
    media_time_cb: Optional[Callable[[int, float], None]] = None,
    _vclock: Optional[Dict[str, Any]] = None,
    mode_swap_plan: Optional[Dict[int, int]] = None,
    director: Optional[Any] = None,
    pause_samples: int = MODESWAP_PAUSE_SAMPLES_DEFAULT,
) -> Dict[str, Any]:
    """Stream-encode RGB frames and audio iterators into a 2-channel Stereo Movie Mode v2 WAV."""
    np_m, sp_signal, _ = _load_nbsc_dsp_backends()
    c = profile.codec_cfg
    wp = int(c.weave_mode if weave_pattern is None else weave_pattern) & 0x03
    tspec, auto_dir = resolve_auto_transport(transport_mode)
    if auto_dir and director is None:
        from .nbsc_movie_v2_director import MovieV2AutoDirector

        director = MovieV2AutoDirector(channels=int(tspec.channels))
    if tspec.channels != 2:
        raise ValueError(f"Expected stereo transport mode (4..6), got {tspec.mode_id}")
    mid = int(tspec.mode_id)
    active_mid = int(mid)
    active_spec = tspec
    dynamic_modes = bool(auto_dir or bool(mode_swap_plan) or (director is not None))
    os.makedirs(os.path.dirname(os.path.abspath(out_wav_path)), exist_ok=True)

    # Pass 1: throwaway peak scan in bounded O(1) RAM
    fdm_gain_aud = _scan_peak_audio_gain(np_m, sp_signal, c, audio_pass1_iter)
    pp_aud_gain = min(3.0 * (0.50 / 0.28), fdm_gain_aud * (0.50 / 0.28))

    # Pass 2 audio conditioner (keep headroom below FDM pilot if dynamic swaps can occur)
    la_max_hz = (
        min(6500.0, 0.55 * float(c.channel_lp_hz))
        if (mid == TRANSPORT_STEREO_PINGPONG and not dynamic_modes)
        else float(c.audio_lp_hz)
    )
    la_cfg = AudioLookaheadConfig(
        sr=c.sr,
        fps=c.fps,
        max_cutoff_hz=la_max_hz,
        loud_cutoff_hz=round(0.60 * la_max_hz, 1),
    )
    la_proc = AudioLookaheadProcessor(la_cfg, hook_logger=hook_logger, scene=scene, run_tag=run_tag)
    aud_iter: Optional[Iterator[Any]] = iter(audio_pass2_iter) if audio_pass2_iter is not None else None
    aud_eof = aud_iter is None
    aud_flushed = aud_iter is None

    aud_q = _FloatBlockQueue(np_m)
    if mid != TRANSPORT_STEREO_PINGPONG:
        leadin_n = int(round(0.02 * c.sr))
        aud_q.push_one(np_m.zeros(leadin_n, dtype=np_m.float64))
    else:
        leadin_n = 0

    fade_n = max(2, int(round(0.005 * c.sr)))
    fade_pos = 0

    def _apply_head_fade(blk: Any) -> Any:
        nonlocal fade_pos
        if fade_pos >= fade_n or len(blk) == 0:
            return blk
        n_apply = min(len(blk), fade_n - fade_pos)
        idx = np_m.arange(fade_pos, fade_pos + n_apply, dtype=np_m.float64)
        ramp = 0.5 * (1.0 - np_m.cos(math.pi * idx / float(fade_n - 1)))
        out_b = blk.copy()
        out_b[:n_apply] *= ramp
        fade_pos += n_apply
        return out_b

    def _pop_audio_samples(n_req: int) -> Any:
        nonlocal aud_eof, aud_flushed
        while aud_q.total_len < n_req and not aud_flushed:
            if not aud_eof and aud_iter is not None:
                try:
                    raw_blk = next(aud_iter)
                except StopIteration:
                    aud_eof = True
                    raw_blk = None
                if raw_blk is not None:
                    arr_a = np_m.asarray(raw_blk, dtype=np_m.float64).ravel()
                    if len(arr_a) == 0:
                        continue
                    out_blk = la_proc.push(arr_a)
                    if len(out_blk) > 0:
                        aud_q.push_one(_apply_head_fade(out_blk))
            if aud_eof and not aud_flushed:
                tail_blk = la_proc.flush()
                aud_flushed = True
                if len(tail_blk) > 0:
                    aud_q.push_one(_apply_head_fade(tail_blk))
        if aud_q.total_len < n_req:
            aud_q.push_one(np_m.zeros(n_req - aud_q.total_len, dtype=np_m.float64))
        return aud_q.pop(n_req)

    # Precomputed channel configs, bandpass filters, and sync templates for modes 1..6
    is_cd_opt = bool(getattr(profile, "is_digital_optical", False) or int(getattr(profile, "profile_id", 0)) == 3)
    cfg_bb_split8 = stereo_baseband_cfg(c, luma_only=False)
    cfg_bb_luma = stereo_baseband_cfg(c, luma_only=True)
    cfg_chr = stereo_split_chroma_cfg(c)
    sos_bp = sp_signal.butter(4, [35.0, float(c.channel_lp_hz)], btype="bandpass", fs=float(c.sr), output="sos")
    sos_bb_lp = sp_signal.butter(4, float(c.channel_lp_hz), btype="lowpass", fs=float(c.sr), output="sos")
    bb_gain = 0.86

    tmpl_c = _make_sync_templates(np_m, c)
    tmpl_bb_split8 = _make_sync_templates(np_m, cfg_bb_split8)
    tmpl_bb_luma = _make_sync_templates(np_m, cfg_bb_luma)
    tmpl_chr = _make_sync_templates(np_m, cfg_chr)

    def _make_bp_ols() -> _OverlapSaveBlockFilter:
        return _OverlapSaveBlockFilter(
            np_m,
            (lambda s: np_m.asarray(s, dtype=np_m.float64).copy()) if is_cd_opt else (lambda s: sp_signal.sosfiltfilt(sos_bp, s)),
            core_size=65536,
            halo_size=8192,
        )

    def _make_fdm_enc() -> _MovieFDMEncoderStream:
        return _MovieFDMEncoderStream(
            np_m,
            pilot_hz=c.pilot_hz,
            audio_lp_hz=c.audio_lp_hz,
            vbb_hi_hz=c.vbb_hi_hz,
            audio_gain=fdm_gain_aud,
            sr=c.sr,
        )

    ols_bb_l: Optional[_OverlapSaveBlockFilter] = None
    ols_bb_r: Optional[_OverlapSaveBlockFilter] = None
    ols_fdm_v: Optional[_OverlapSaveBlockFilter] = None
    fdm_enc: Optional[_MovieFDMEncoderStream] = None

    def _bp_filter_slot(w: Any) -> Any:
        if is_cd_opt:
            return w
        if len(w) >= 32:
            return sp_signal.sosfiltfilt(sos_bb_lp, w)
        return w

    def _init_active_pipelines(mode_id: int) -> None:
        nonlocal ols_bb_l, ols_bb_r, ols_fdm_v, fdm_enc
        ols_bb_l = _make_bp_ols() if mode_id == TRANSPORT_STEREO_SPLIT_YC else None
        ols_bb_r = _make_bp_ols() if mode_id == TRANSPORT_STEREO_PARALLEL_LR else None
        ols_fdm_v = _make_bp_ols() if mode_id != TRANSPORT_STEREO_PINGPONG else None
        fdm_enc = _make_fdm_enc() if mode_id != TRANSPORT_STEREO_PINGPONG else None

    _init_active_pipelines(active_mid)

    q_l = _FloatBlockQueue(np_m)
    q_r = _FloatBlockQueue(np_m)
    q_fdm_v = _FloatBlockQueue(np_m)
    q_pp_aud_l = _FloatBlockQueue(np_m)
    q_pp_aud_r = _FloatBlockQueue(np_m)

    hdr = build_movie_v2_stream_header(profile, weave_pattern=wp, transport_mode=mid)
    leader_wave, fdm_start = build_movie_v2_leader_wave(np_m, hdr, sr=c.sr, worn_deck=worn_deck)

    analyzer = SketchyActivityAnalyzer(c, weave_pattern=wp)
    written_samples = 0
    emitted_vid_samples = 0
    tx_lines_sum = 0
    frames_encoded = 0
    video_fields_emitted = 0
    field_parity_cnt = 0
    pp_slot_idx = 0
    burst_active = False
    fi_3_counter = 0
    band_warm_fields = [0] * c.grid_rows
    eff_fps_ewma = float(c.fps)
    encoder_truths: List[EncoderFrameTruth] = []
    encoder_timeline: List[Dict[str, Any]] = []
    swap_events: List[Dict[str, Any]] = []
    mode_frame_counts: Dict[int, int] = {}
    prev_src_idx: Optional[int] = None
    perm_cache: Dict[Tuple[int, int], List[int]] = {}

    def _get_perm(n_lines: int, pref: int) -> List[int]:
        key = (n_lines, pref)
        p = perm_cache.get(key)
        if p is None:
            p = build_interleave_perm(n_lines, safe_interleave_stride(n_lines, pref))
            perm_cache[key] = p
        return p

    with wave.open(out_wav_path, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(c.sr)
        lead_stereo = np_m.column_stack([leader_wave, leader_wave])
        pcm_lead = np_m.clip(np_m.round(lead_stereo * 32767.0), -32767, 32767).astype("<i2")
        wf.writeframes(pcm_lead.tobytes())
        written_samples += len(leader_wave)

        def _write_stereo_pair(seg_l: Any, seg_r: Any, *, eof_fade: bool = False) -> None:
            nonlocal written_samples
            n = min(len(seg_l), len(seg_r))
            if n <= 0:
                return
            sl = np_m.clip(seg_l[:n], -0.97, 0.97)
            sr_w = np_m.clip(seg_r[:n], -0.97, 0.97)
            if eof_fade:
                tail_fade = min(n, max(16, int(round(0.005 * c.sr))))
                if tail_fade > 1:
                    idx_tf = np_m.arange(tail_fade, dtype=np_m.float64)
                    ramp = 0.5 * (1.0 + np_m.cos(math.pi * idx_tf / float(tail_fade - 1)))
                    sl = sl.copy()
                    sr_w = sr_w.copy()
                    sl[-tail_fade:] *= ramp
                    sr_w[-tail_fade:] *= ramp
            st_arr = np_m.column_stack([sl, sr_w])
            pcm = np_m.clip(np_m.round(st_arr * 32767.0), -32767, 32767).astype("<i2")
            wf.writeframes(pcm.tobytes())
            written_samples += n

        def _drain_stereo(force: bool = False, *, eof_fade: Optional[bool] = None) -> None:
            use_eof_fade = force if eof_fade is None else bool(eof_fade)
            if active_mid in (TRANSPORT_MONO_BASE, TRANSPORT_MONO_DIRTY_ROW, TRANSPORT_MONO_BURST_3_1):
                min_v = 1 if force else 16384
                while q_fdm_v.total_len >= min_v:
                    take = q_fdm_v.total_len if force else min(q_fdm_v.total_len, 32768)
                    v_seg = q_fdm_v.pop(take)
                    a_seg = _pop_audio_samples(take)
                    for fb in fdm_enc.push(v_seg, a_seg):  # type: ignore[union-attr]
                        q_l.push_one(fb)
                if force and fdm_enc is not None:
                    for fb in fdm_enc.flush():
                        if len(fb) > 0:
                            q_l.push_one(fb)
                while q_l.total_len > 0:
                    take = q_l.total_len if force else min(q_l.total_len, 32768)
                    seg_m = q_l.pop(take)
                    is_last = use_eof_fade and (q_l.total_len == 0)
                    _write_stereo_pair(seg_m, seg_m, eof_fade=is_last)
            elif active_mid == TRANSPORT_STEREO_PINGPONG:
                min_b = 1 if force else 16384
                while (
                    q_l.total_len >= min_b
                    and q_r.total_len >= min_b
                    and q_pp_aud_l.total_len >= min_b
                    and q_pp_aud_r.total_len >= min_b
                ):
                    take = min(q_l.total_len, q_r.total_len, q_pp_aud_l.total_len, q_pp_aud_r.total_len)
                    if not force:
                        take = min(take, 32768)
                    vl = bb_gain * q_l.pop(take) + q_pp_aud_l.pop(take)
                    vr = bb_gain * q_r.pop(take) + q_pp_aud_r.pop(take)
                    is_last = use_eof_fade and (min(q_l.total_len, q_r.total_len) == 0)
                    _write_stereo_pair(vl, vr, eof_fade=is_last)
            elif active_mid == TRANSPORT_STEREO_SPLIT_YC:
                min_v = 1 if force else 16384
                while q_fdm_v.total_len >= min_v:
                    take = q_fdm_v.total_len if force else min(q_fdm_v.total_len, 32768)
                    v_seg = q_fdm_v.pop(take)
                    a_seg = _pop_audio_samples(take)
                    for fb in fdm_enc.push(v_seg, a_seg):  # type: ignore[union-attr]
                        q_r.push_one(fb)
                if force and fdm_enc is not None:
                    for fb in fdm_enc.flush():
                        if len(fb) > 0:
                            q_r.push_one(fb)
                while q_l.total_len > 0 and q_r.total_len > 0:
                    take = min(q_l.total_len, q_r.total_len)
                    is_last = use_eof_fade and (q_l.total_len == take) and (q_r.total_len == take)
                    _write_stereo_pair(bb_gain * q_l.pop(take), q_r.pop(take), eof_fade=is_last)
            else:
                # Mode 6: Ch L = FDM, Ch R = Baseband
                min_v = 1 if force else 16384
                while q_fdm_v.total_len >= min_v:
                    take = q_fdm_v.total_len if force else min(q_fdm_v.total_len, 32768)
                    v_seg = q_fdm_v.pop(take)
                    a_seg = _pop_audio_samples(take)
                    for fb in fdm_enc.push(v_seg, a_seg):  # type: ignore[union-attr]
                        q_l.push_one(fb)
                if force and fdm_enc is not None:
                    for fb in fdm_enc.flush():
                        if len(fb) > 0:
                            q_l.push_one(fb)
                while q_l.total_len > 0 and q_r.total_len > 0:
                    take = min(q_l.total_len, q_r.total_len)
                    is_last = use_eof_fade and (q_l.total_len == take) and (q_r.total_len == take)
                    _write_stereo_pair(q_l.pop(take), bb_gain * q_r.pop(take), eof_fade=is_last)

        def _flush_active_mode(*, is_eof: bool) -> None:
            if is_eof:
                guard_len = int(c.field_samples)
                z_g = np_m.zeros(guard_len, dtype=np_m.float64)
                if active_mid == TRANSPORT_STEREO_PINGPONG:
                    q_l.push_one(z_g)
                    q_r.push_one(z_g)
                if ols_bb_l is not None:
                    q_l.push_blocks(ols_bb_l.push(z_g))
                if ols_bb_r is not None:
                    q_r.push_blocks(ols_bb_r.push(z_g))
                if ols_fdm_v is not None:
                    q_fdm_v.push_blocks(ols_fdm_v.push(z_g))
            if ols_bb_l is not None:
                q_l.push_blocks(ols_bb_l.flush())
            if ols_bb_r is not None:
                q_r.push_blocks(ols_bb_r.flush())
            if ols_fdm_v is not None:
                q_fdm_v.push_blocks(ols_fdm_v.flush())
            if active_mid == TRANSPORT_STEREO_PINGPONG:
                if q_l.total_len > q_pp_aud_l.total_len:
                    q_pp_aud_l.push_one(np_m.zeros(q_l.total_len - q_pp_aud_l.total_len, dtype=np_m.float64))
                if q_r.total_len > q_pp_aud_r.total_len:
                    q_pp_aud_r.push_one(np_m.zeros(q_r.total_len - q_pp_aud_r.total_len, dtype=np_m.float64))
            _drain_stereo(force=True, eof_fade=is_eof)

        def _emit_item(it: Dict[str, Any]) -> None:
            nonlocal frames_encoded, video_fields_emitted, field_parity_cnt, prev_src_idx, emitted_vid_samples, tx_lines_sum, eff_fps_ewma
            nonlocal active_mid, active_spec, pp_slot_idx, burst_active, fi_3_counter
            if collect_truths:
                encoder_truths.append(it["truth"])

            t_cur_s = float(emitted_vid_samples) / float(c.sr)
            req_next: Optional[int] = None
            if mode_swap_plan and (frames_encoded in mode_swap_plan):
                req_next = int(mode_swap_plan[frames_encoded])
            elif director is not None and frames_encoded > 0:
                req_next = director.observe_and_decide(it, active_mid, t_cur_s)

            if req_next is not None and int(req_next) != int(active_mid):
                new_spec = get_transport_spec(int(req_next))
                from_m = int(active_mid)
                to_m = int(new_spec.mode_id)
                sw_cfg = modeswap_header_cfg(from_m, c)
                if from_m == TRANSPORT_STEREO_PINGPONG:
                    sw_tmpl = tmpl_bb_split8
                elif from_m == TRANSPORT_STEREO_SPLIT_YC:
                    sw_tmpl = tmpl_chr
                else:
                    sw_tmpl = tmpl_c
                swap_arr = encode_modeswap_frame_wave(
                    np_m,
                    from_m,
                    to_m,
                    int(pause_samples),
                    it["bitmap"],
                    sw_cfg,
                    sw_tmpl[0][0],
                    sw_tmpl[1],
                )
                sw_len = len(swap_arr)
                s0_sw = emitted_vid_samples
                emitted_vid_samples += sw_len
                swap_events.append({
                    "field_idx": int(frames_encoded),
                    "from_mode": from_m,
                    "to_mode": to_m,
                    "pause_samples": int(pause_samples),
                    "t_sec": round(float(s0_sw) / float(c.sr), 4),
                })
                if _vclock is not None:
                    _vclock["emitted_samples"] = emitted_vid_samples
                    _vclock["fields"] = frames_encoded + 1

                if from_m == TRANSPORT_STEREO_PINGPONG:
                    v_ch = pp_slot_idx % 2
                    a_slot = np_m.clip(_pop_audio_samples(sw_len) * pp_aud_gain, -0.68, 0.68)
                    taper = min(6, sw_len // 8)
                    if taper >= 2:
                        t_ramp = 0.5 * (
                            1.0 - np_m.cos(math.pi * np_m.arange(taper, dtype=np_m.float64) / float(taper - 1))
                        )
                        a_slot[:taper] *= t_ramp
                        a_slot[-taper:] *= t_ramp[::-1]
                    z_v = np_m.zeros(sw_len, dtype=np_m.float64)
                    sw_filt = _bp_filter_slot(swap_arr)
                    if v_ch == 0:
                        q_l.push_one(sw_filt)
                        q_r.push_one(z_v)
                        q_pp_aud_l.push_one(z_v)
                        q_pp_aud_r.push_one(a_slot)
                    else:
                        q_l.push_one(z_v)
                        q_r.push_one(sw_filt)
                        q_pp_aud_l.push_one(a_slot)
                        q_pp_aud_r.push_one(z_v)
                elif from_m == TRANSPORT_STEREO_SPLIT_YC:
                    q_l.push_blocks(ols_bb_l.push(np_m.zeros(sw_len, dtype=np_m.float64)))  # type: ignore[union-attr]
                    q_fdm_v.push_blocks(ols_fdm_v.push(swap_arr))  # type: ignore[union-attr]
                elif from_m == TRANSPORT_STEREO_PARALLEL_LR:
                    q_fdm_v.push_blocks(ols_fdm_v.push(swap_arr))  # type: ignore[union-attr]
                    q_r.push_blocks(ols_bb_r.push(np_m.zeros(sw_len, dtype=np_m.float64)))  # type: ignore[union-attr]
                else:
                    q_fdm_v.push_blocks(ols_fdm_v.push(swap_arr))  # type: ignore[union-attr]

                # Flush cleanly at mode boundary without tail fade (keeps written_samples == fdm_start + emitted_vid_samples)
                _flush_active_mode(is_eof=False)
                _init_active_pipelines(to_m)

                if collect_timeline:
                    s0_abs_sw = fdm_start + s0_sw
                    encoder_timeline.append({
                        "field_idx": int(frames_encoded),
                        "t_start_ms": round(float(s0_abs_sw) * 1000.0 / float(c.sr), 3),
                        "t_end_ms": round(float(s0_abs_sw + sw_len) * 1000.0 / float(c.sr), 3),
                        "dt_ms": round(float(sw_len) * 1000.0 / float(c.sr), 3),
                        "inst_fps": round(float(c.sr) / float(max(1, sw_len)), 4),
                        "src_frame_idx": int(it["frame_idx"]),
                        "src_frame_delta": 0,
                        "mode_swap": True,
                        "swap_from": from_m,
                        "swap_to": to_m,
                        "pause_samples": int(pause_samples),
                        "tx_lines_count": 0,
                        "interlace_step": 0,
                        "band_tx_mask": 0,
                        "transport_mode": from_m,
                        "frame_mode": 0,
                        "cb_phase": 0,
                        "scene_cut": True,
                        "scrub_slot": 0,
                        "bitmap_hex": "ff" * max(6, (c.n_tiles + 7) // 8),
                        "frame_mad": round(float(it.get("frame_mad", 0.0)), 5),
                        "mv_active_tiles": int(it.get("mv_active_tiles", 0)),
                        "mv_coherence": float(it.get("mv_coherence", 0.0)),
                        "dark_luma_frac": float(it.get("dark_luma_frac", 0.0)),
                        "mean_luma": float(it.get("mean_luma", 0.0)),
                    })

                frames_encoded += 1
                active_mid = to_m
                active_spec = new_spec
                pp_slot_idx = 0
                burst_active = False
                fi_3_counter = 0
                field_parity_cnt = 0
                band_warm_fields[:] = [0] * c.grid_rows
                it = dict(it)
                it["bitmap"] = [1] * c.n_tiles

            cur_f_par = field_parity_cnt % max(1, c.interlace)
            if active_spec.variable_length:
                plan = select_field_transport_plan(
                    it["bitmap"],
                    c.grid_rows,
                    c.grid_cols,
                    band_warm_fields,
                    it["scrub_slot"],
                    c.scrub_bands,
                    it.get("frame_mad", 0.0),
                    it.get("mv_active_tiles", 0),
                    bool(it["scene_cut"]),
                    bool(it.get("in_post_cut_cooldown", False)),
                    active_spec,
                    burst_active,
                    cur_f_par,
                    fi_3_counter,
                    height=c.height,
                )
                burst_active = bool(plan["burst_active"])
                istep = int(plan["interlace_step"])
                bmask = int(plan["band_tx_mask"])
                tx_rows = plan["tx_rows"]
                bfi = int(plan["burst_fi"])
                f_par = int(plan["field_parity"])
                n_tx = len(tx_rows)
                fi_3_counter = (fi_3_counter + 1) % 3
            else:
                istep = int(c.interlace)
                bmask = (1 << c.grid_rows) - 1
                f_par = cur_f_par
                tx_rows = list(range(f_par, c.height, c.interlace))
                bfi = 0
                n_tx = len(tx_rows)

            slot_len = stereo_slot_samples(active_mid, c, n_tx)
            extra_hb = int(active_spec.extra_hdr_bytes)

            if active_mid in (TRANSPORT_MONO_BASE, TRANSPORT_MONO_DIRTY_ROW, TRANSPORT_MONO_BURST_3_1):
                p_m = _get_perm(n_tx, c.interleave_stride)
                w_m = _encode_stereo_channel_field(
                    np_m,
                    it,
                    c,
                    p_m,
                    *tmpl_c,
                    tx_rows,
                    chroma_mode="split8",
                    include_header=True,
                    band_tx_mask=bmask,
                    interlace_step=istep,
                    burst_fi=bfi,
                    field_parity=f_par,
                    extra_hdr_bytes=extra_hb,
                )
                if len(w_m) < slot_len:
                    w_m = np_m.concatenate([w_m, np_m.zeros(slot_len - len(w_m), dtype=np_m.float64)])
                q_fdm_v.push_blocks(ols_fdm_v.push(w_m[:slot_len]))  # type: ignore[union-attr]
            elif active_mid == TRANSPORT_STEREO_PINGPONG:
                v_ch = pp_slot_idx % 2
                pp_slot_idx += 1
                p_bb = _get_perm(n_tx, cfg_bb_split8.interleave_stride)
                w_v = _encode_stereo_channel_field(
                    np_m,
                    it,
                    cfg_bb_split8,
                    p_bb,
                    *tmpl_bb_split8,
                    tx_rows,
                    chroma_mode="split8",
                    include_header=True,
                    band_tx_mask=bmask,
                    interlace_step=istep,
                    burst_fi=bfi,
                    field_parity=f_par,
                    extra_hdr_bytes=2,
                )
                if len(w_v) < slot_len:
                    w_v = np_m.concatenate([w_v, np_m.zeros(slot_len - len(w_v), dtype=np_m.float64)])
                w_v_f = _bp_filter_slot(w_v[:slot_len])
                a_slot = np_m.clip(_pop_audio_samples(slot_len) * pp_aud_gain, -0.68, 0.68)
                taper = min(6, slot_len // 8)
                if taper >= 2:
                    t_ramp = 0.5 * (
                        1.0 - np_m.cos(math.pi * np_m.arange(taper, dtype=np_m.float64) / float(taper - 1))
                    )
                    a_slot[:taper] *= t_ramp
                    a_slot[-taper:] *= t_ramp[::-1]
                z_v = np_m.zeros(slot_len, dtype=np_m.float64)
                if v_ch == 0:
                    q_l.push_one(w_v_f)
                    q_r.push_one(z_v)
                    q_pp_aud_l.push_one(z_v)
                    q_pp_aud_r.push_one(a_slot)
                else:
                    q_l.push_one(z_v)
                    q_r.push_one(w_v_f)
                    q_pp_aud_l.push_one(a_slot)
                    q_pp_aud_r.push_one(z_v)
            elif active_mid == TRANSPORT_STEREO_SPLIT_YC:
                p_l = _get_perm(n_tx, cfg_bb_luma.interleave_stride)
                p_r = _get_perm(n_tx, cfg_chr.interleave_stride)
                w_l = _encode_stereo_channel_field(
                    np_m,
                    it,
                    cfg_bb_luma,
                    p_l,
                    *tmpl_bb_luma,
                    tx_rows,
                    chroma_mode="luma_only",
                    include_header=False,
                    band_tx_mask=bmask,
                    interlace_step=istep,
                    burst_fi=bfi,
                    field_parity=f_par,
                    extra_hdr_bytes=2,
                )
                w_r = _encode_stereo_channel_field(
                    np_m,
                    it,
                    cfg_chr,
                    p_r,
                    *tmpl_chr,
                    tx_rows,
                    chroma_mode="chroma16",
                    include_header=True,
                    band_tx_mask=bmask,
                    interlace_step=istep,
                    burst_fi=bfi,
                    field_parity=f_par,
                    extra_hdr_bytes=2,
                )
                if len(w_l) < slot_len:
                    w_l = np_m.concatenate([w_l, np_m.zeros(slot_len - len(w_l), dtype=np_m.float64)])
                if len(w_r) < slot_len:
                    w_r = np_m.concatenate([w_r, np_m.zeros(slot_len - len(w_r), dtype=np_m.float64)])
                q_l.push_blocks(ols_bb_l.push(w_l[:slot_len]))  # type: ignore[union-attr]
                q_fdm_v.push_blocks(ols_fdm_v.push(w_r[:slot_len]))  # type: ignore[union-attr]
            else:
                ov_l = int(c.vs_samples + int(c.hdr_samples) + 16 * int(c.hdr_spb) + c.hs)
                ov_r = int(
                    cfg_bb_split8.vs_samples
                    + int(cfg_bb_split8.hdr_samples)
                    + 16 * int(cfg_bb_split8.hdr_spb)
                    + cfg_bb_split8.hs
                )
                rows_l, rows_r = split_parallel_rows(tx_rows, c.nom_line, cfg_bb_split8.nom_line, ov_l, ov_r)
                p_l = _get_perm(len(rows_l), c.interleave_stride)
                p_r = _get_perm(len(rows_r), cfg_bb_split8.interleave_stride)
                w_l = _encode_stereo_channel_field(
                    np_m,
                    it,
                    c,
                    p_l,
                    *tmpl_c,
                    rows_l,
                    chroma_mode="split8",
                    include_header=True,
                    band_tx_mask=bmask,
                    interlace_step=istep,
                    burst_fi=bfi,
                    field_parity=f_par,
                    extra_hdr_bytes=2,
                )
                w_r = _encode_stereo_channel_field(
                    np_m,
                    it,
                    cfg_bb_split8,
                    p_r,
                    *tmpl_bb_split8,
                    rows_r,
                    chroma_mode="split8",
                    include_header=True,
                    band_tx_mask=bmask,
                    interlace_step=istep,
                    burst_fi=bfi,
                    field_parity=f_par,
                    extra_hdr_bytes=2,
                )
                if len(w_l) < slot_len:
                    w_l = np_m.concatenate([w_l, np_m.zeros(slot_len - len(w_l), dtype=np_m.float64)])
                if len(w_r) < slot_len:
                    w_r = np_m.concatenate([w_r, np_m.zeros(slot_len - len(w_r), dtype=np_m.float64)])
                q_fdm_v.push_blocks(ols_fdm_v.push(w_l[:slot_len]))  # type: ignore[union-attr]
                q_r.push_blocks(ols_bb_r.push(w_r[:slot_len]))  # type: ignore[union-attr]

            if it["scene_cut"] or it.get("in_post_cut_cooldown", False):
                band_warm_fields[:] = [0] * c.grid_rows
            else:
                for ty in range(c.grid_rows):
                    if (bmask >> ty) & 1:
                        band_warm_fields[ty] = min(16, band_warm_fields[ty] + 1)

            mode_frame_counts[active_mid] = mode_frame_counts.get(active_mid, 0) + 1
            s0_rel = emitted_vid_samples
            emitted_vid_samples += slot_len
            tx_lines_sum += n_tx
            video_fields_emitted += 1
            field_parity_cnt += 1
            inst_fps_cur = float(c.sr) / float(max(1, slot_len))
            eff_fps_ewma = 0.70 * eff_fps_ewma + 0.30 * inst_fps_cur
            if _vclock is not None:
                _vclock["emitted_samples"] = emitted_vid_samples
                _vclock["fields"] = frames_encoded + 1
                _vclock["video_fields"] = video_fields_emitted
                _vclock["eff_fps"] = eff_fps_ewma

            _drain_stereo(force=False, eof_fade=False)
            if collect_timeline:
                s0 = fdm_start + s0_rel
                dt_ms = float(slot_len) * 1000.0 / float(c.sr)
                src_i = int(it["frame_idx"])
                src_d = (src_i - prev_src_idx) if prev_src_idx is not None else 0
                prev_src_idx = src_i
                pkt_b, bm_b = pack_preframe_header_bytes(
                    it["frame_mode"],
                    it["cb_phase"],
                    it["scene_cut"],
                    it["scrub_slot"],
                    it["bitmap"],
                    weave_flag=int(it.get("weave_flag", 0)),
                    n_tiles=c.n_tiles,
                    band_tx_mask=(bmask if active_spec.variable_length else None),
                    interlace_step=istep,
                    burst_fi=bfi,
                )
                tr = it["truth"]
                bm_hex_s = bm_b.hex()
                encoder_timeline.append({
                    "field_idx": int(frames_encoded),
                    "t_start_ms": round(float(s0) * 1000.0 / float(c.sr), 3),
                    "t_end_ms": round(float(s0 + slot_len) * 1000.0 / float(c.sr), 3),
                    "dt_ms": round(dt_ms, 3),
                    "inst_fps": round(1000.0 / max(1e-3, dt_ms), 4),
                    "src_frame_idx": src_i,
                    "src_frame_delta": int(src_d),
                    "header_hex": pkt_b.hex(),
                    "weave_pattern": int(wp),
                    "weave_flag": int(it.get("weave_flag", 0)),
                    "frame_mode": int(it["frame_mode"]),
                    "cb_phase": int(it["cb_phase"]),
                    "scene_cut": bool(it["scene_cut"]),
                    "scrub_slot": int(it["scrub_slot"]),
                    "tx_lines_count": int(n_tx),
                    "interlace_step": int(istep),
                    "band_tx_mask": int(bmask),
                    "transport_mode": active_mid,
                    "profile": str(profile.name),
                    "grid_cols": int(c.grid_cols),
                    "grid_rows": int(c.grid_rows),
                    "n_tiles": int(c.n_tiles),
                    "bitmap_hex": bm_hex_s,
                    "frozen_tiles": len(tr.frozen_tiles),
                    "mv_active_tiles": int(it.get("mv_active_tiles", 0)),
                    "mv_coherence": float(it.get("mv_coherence", 0.0)),
                    "dark_luma_frac": float(it.get("dark_luma_frac", 0.0)),
                    "mean_luma": float(it.get("mean_luma", 0.0)),
                    "frame_mad": round(float(it.get("frame_mad", 0.0)), 5),
                })
            frames_encoded += 1
            if progress_cb is not None:
                progress_cb(frames_encoded)
            if media_time_cb is not None:
                media_time_cb(
                    frames_encoded,
                    float(emitted_vid_samples) / float(max(1, c.sr)),
                )

        for fi, rgb in enumerate(rgb_frame_iter):
            fr_f = np_m.asarray(rgb, dtype=np_m.float64) / 255.0
            R, G, B = fr_f[:, :, 0], fr_f[:, :, 1], fr_f[:, :, 2]
            Y_im = np_m.clip(0.299 * R + 0.587 * G + 0.114 * B, 0.0, 1.0)
            Cb_im = np_m.clip(-0.168736 * R - 0.331264 * G + 0.5 * B + 0.5, 0.0, 1.0)
            Cr_im = np_m.clip(0.5 * R - 0.418688 * G - 0.081312 * B + 0.5, 0.0, 1.0)
            it = analyzer.push_frame(fi, Y_im, Cb_im, Cr_im)
            if it is not None:
                _emit_item(it)

        for it in analyzer.flush():
            _emit_item(it)

        # Clean trailing zero guard frame + EOF fade
        _flush_active_mode(is_eof=True)
        if bool(getattr(profile, "is_digital_optical", False) or int(profile.profile_id) == 3):
            pad_sec = compute_cdda_sector_pad_samples(written_samples)
            if pad_sec > 0:
                z_pad = np_m.zeros(pad_sec, dtype=np_m.float64)
                _write_stereo_pair(z_pad, z_pad, eof_fade=False)

    eff_mean_fps = (
        float(frames_encoded) * float(c.sr) / float(max(1, emitted_vid_samples))
        if emitted_vid_samples > 0
        else float(c.fps)
    )
    return {
        "out_wav_path": out_wav_path,
        "profile_name": profile.name,
        "profile_id": int(profile.profile_id),
        "weave_pattern": int(wp),
        "transport_mode": mid,
        "transport_name": str(tspec.name),
        "auto_director": bool(auto_dir or director is not None),
        "mode_swaps": swap_events,
        "mode_frame_counts": mode_frame_counts,
        "channels": 2,
        "variable_fps": bool(True or swap_events),
        "fps": float(c.fps),
        "effective_fps": round(eff_mean_fps, 4),
        "effective_mean_fps": round(eff_mean_fps, 4),
        "mean_tx_lines": round(float(tx_lines_sum) / float(max(1, frames_encoded)), 2),
        "frames_encoded": int(frames_encoded),
        "emitted_vid_samples": int(emitted_vid_samples),
        "written_samples": int(written_samples),
        "sample_rate": int(c.sr),
        "sector_aligned": bool(written_samples % 588 == 0),
        "fdm_start_sample": int(fdm_start),
        "audio_leadin_samples": int(leadin_n),
        "fdm_gain_aud": float(fdm_gain_aud),
        "min_audio_cutoff_hz": float(la_proc.min_cutoff_seen),
        "min_audio_gain": float(la_proc.min_gain_seen),
        "stream_header": hdr.to_dict(),
        "encoder_truths": encoder_truths if collect_truths else [],
        "encoder_timeline": encoder_timeline if collect_timeline else [],
    }


class _ChannelSignalState:
    """Bounded EQ, porch/tap memory, and V-Sync/H-Sync helper for one physical stereo track."""

    def __init__(self, ch_idx: int, cfg: Any, *, np_mod: Any, speed_init: float, sr: int, bb_gain: float = 0.78) -> None:
        self.ch_idx = int(ch_idx)
        self.cfg = cfg
        self._np = np_mod
        self.sr = int(sr)
        self.speed_init = float(speed_init)
        self._bb_gain = float(bb_gain)
        self.vbb_hi_eff = float(cfg.vbb_hi_hz)
        self._eq_cache: Dict[int, Any] = {}
        self._vid_ols = _OverlapSaveBlockFilter(np_mod, self._wiener_eq_block, core_size=8192, halo_size=2048)
        self.rx_buf = np_mod.empty(0, dtype=np_mod.float64)
        self.rx_origin: int = 0
        self.vs_len_s = max(32, int(round(float(cfg.vs_samples) / self.speed_init)))
        self.kern_vs = np_mod.ones(self.vs_len_s, dtype=np_mod.float64) / float(self.vs_len_s)
        self.hs_eff = max(6, int(round(float(cfg.hs) / self.speed_init)))
        self.sync_p = np_mod.concatenate([
            np_mod.full(self.hs_eff // 2, -0.92, dtype=np_mod.float64),
            np_mod.full(self.hs_eff - (self.hs_eff // 2), +0.92, dtype=np_mod.float64),
        ])
        self.line_off_np = np_mod.arange(cfg.nom_line, dtype=np_mod.float64)
        self.yx_dec_src = np_mod.linspace(0.0, float(cfg.tx_w - 1), cfg.act_y) if cfg.act_y > 0 else None
        self.yx_dec_dst = np_mod.arange(cfg.tx_w, dtype=np_mod.float64) if cfg.act_y > 0 else None
        self.cx_dec_src = None
        self.cx_dec_dst = None
        self.est_stride = float(cfg.nom_line) / self.speed_init
        self.ewma_dc: List[Optional[float]] = [None, None]
        self.ewma_step_taps: Optional[Tuple[float, ...]] = None
        self.span_hist: List[float] = []
        self.span_hist_pos: List[float] = []
        self.span_hist_neg: List[float] = []

    def configure_chroma_interp(self, chroma16: bool) -> None:
        if self.cfg.act_c <= 0:
            return
        np = self._np
        out_len = (2 * self.cfg.cw_half) if chroma16 else self.cfg.cw_half
        eff_c = (self.cfg.act_c - 1) if self.cfg.act_c >= 6 else self.cfg.act_c
        self.cx_dec_src = np.linspace(0.0, float(out_len - 1), max(2, eff_c))
        self.cx_dec_dst = np.arange(out_len, dtype=np.float64)

    def _wiener_eq_block(self, ext: Any) -> Any:
        np = self._np
        n = len(ext)
        if n < 16:
            return ext.copy()
        w_eq = self._eq_cache.get(n)
        if w_eq is None:
            fr = np.fft.rfftfreq(n, d=1.0 / float(self.sr))
            f_eff = fr / max(0.85, min(1.15, self.speed_init))
            vbb_hi = max(1000.0, float(self.vbb_hi_eff))
            u = np.maximum(0.0, f_eff - 1.02 * vbb_hi) / max(0.22 * vbb_hi, 1.0)
            lp = np.exp(-0.5 * (u * u))
            bell = np.exp(-0.5 * ((f_eff - 0.72 * vbb_hi) / max(0.28 * vbb_hi, 1.0)) ** 2)
            bell_dc = math.exp(-0.5 * ((0.0 - 0.72) / 0.28) ** 2)
            w_eq = (((1.0 + 0.12 * bell) / (1.0 + 0.12 * bell_dc)) * lp) / max(0.25, self._bb_gain)
            self._eq_cache[n] = w_eq
        return np.fft.irfft(np.fft.rfft(ext) * w_eq, n=n)

    def push_samples(self, arr: Any) -> None:
        np = self._np
        if len(arr) == 0:
            return
        eq_blocks = self._vid_ols.push(np.asarray(arr, dtype=np.float64))
        if eq_blocks:
            blk = np.concatenate(eq_blocks) if len(eq_blocks) > 1 else eq_blocks[0]
            self.rx_buf = np.concatenate([self.rx_buf, blk]) if len(self.rx_buf) > 0 else blk.copy()

    def flush(self) -> None:
        np = self._np
        fl = self._vid_ols.flush()
        if fl:
            blk = np.concatenate(fl) if len(fl) > 1 else fl[0]
            self.rx_buf = np.concatenate([self.rx_buf, blk]) if len(self.rx_buf) > 0 else blk.copy()

    def trim(self, keep_before: int) -> None:
        del_n = int(keep_before) - self.rx_origin
        if del_n >= 4096 and del_n <= len(self.rx_buf):
            self.rx_buf = self.rx_buf[del_n:].copy()
            self.rx_origin = int(keep_before)

    def local_vsync_metrics(
        self, g_lo: int, g_hi: int, field_indices: Sequence[int] = (0, 1)
    ) -> Optional[Tuple[int, Dict[int, Tuple[Any, Any]]]]:
        np = self._np
        rx_end = self.rx_origin + len(self.rx_buf)
        s0 = max(self.rx_origin, int(g_lo))
        s1 = min(rx_end, int(g_hi))
        if s1 - s0 < 8:
            return None
        pad = self.vs_len_s
        w0 = max(self.rx_origin, s0 - pad)
        w1 = min(rx_end, s1 + pad)
        seg = self.rx_buf[w0 - self.rx_origin : w1 - self.rx_origin]
        rms_seg = np.maximum(0.004, np.sqrt(np.maximum(1e-5, np.convolve(seg * seg, self.kern_vs, mode="same"))))
        t_win = np.arange(len(seg), dtype=np.float64) / float(self.sr)
        sl = slice(s0 - w0, s1 - w0)
        res: Dict[int, Tuple[Any, Any]] = {}
        for fi in field_indices:
            f_hz = MOVIE_V2_FIELD_SYNC_HZ[int(fi) % len(MOVIE_V2_FIELD_SYNC_HZ)]
            mix = seg * np.exp(-1j * 2.0 * math.pi * (float(f_hz) * self.speed_init) * t_win)
            env = np.abs(np.convolve(mix, self.kern_vs, mode="same"))
            res[int(fi)] = (env / rms_seg, env)
            res[int(fi)] = (res[int(fi)][0][sl], res[int(fi)][1][sl])
        return s0, res


class NBSCMovieV2StereoStreamDecoder:
    """O(1)-RAM streaming decoder for NBSC+ Movie Mode v2 Stereo Transports (modes 4, 5, 6)."""

    is_stereo: bool = True

    def __init__(
        self,
        header: NBSCStreamHeader,
        speed_init: float = 1.0,
        start_abs: int = 0,
        sample_rate: int = SAMPLE_RATE,
        *,
        enable_crt: bool = True,
        enable_chroma_coring: bool = True,
        early_exit: bool = True,
        throttle_cfg: Optional[AutoThrottleConfig] = None,
        telemetry: Optional[TelemetryEngine] = None,
        scene: str = "",
        run_tag: str = "",
        clean_refs_160: Optional[Sequence[Any]] = None,
        throttle_matched_refs_160: Optional[Sequence[Any]] = None,
        speed_comp_factor: float = 1.0,
        allow_continuous_freewheel: bool = False,
    ) -> None:
        self._np, self._sp_signal, self._sp_ndimage = _load_nbsc_dsp_backends()
        np = self._np

        self.header = header
        base_prof = get_tape_profile_by_id(header.movie_v2_profile_id)
        g_cols, g_rows = header.movie_v2_grid_dims
        self.profile = profile_with_grid(base_prof, g_cols, g_rows)
        self.cfg = self.profile.codec_cfg
        c = self.cfg
        self.weave_pattern = int(header.movie_v2_weave_pattern) & 0x03
        self.transport_spec = get_transport_spec(header.movie_v2_transport_mode)
        self.mid = int(self.transport_spec.mode_id)
        if self.transport_spec.channels != 2:
            raise ValueError(f"Expected stereo mode (4..6), got {self.mid}")
        self.sr = int(sample_rate or c.sr)
        self.speed_init = max(0.75, min(1.30, float(speed_init or 1.0)))
        self.speed_ratio = self.speed_init
        self._start_abs = max(0, int(start_abs))
        self._enable_crt = bool(enable_crt)
        self._enable_chroma_coring = bool(enable_chroma_coring)
        self._early_exit = bool(early_exit)
        self.allow_continuous_freewheel: bool = bool(allow_continuous_freewheel)

        self.telemetry = telemetry
        self._scene = str(scene)
        self._run_tag = str(run_tag)
        self._clean_refs_160 = list(clean_refs_160) if clean_refs_160 else None
        self._throttle_matched_refs_160 = (
            list(throttle_matched_refs_160) if throttle_matched_refs_160 else None
        )
        self._speed_comp_factor = float(speed_comp_factor or 1.0)
        self.throttle = AutoThrottleController(throttle_cfg) if throttle_cfg is not None else None
        self._dec_decision = (
            self.throttle.current_decision()
            if self.throttle is not None
            else ThrottleDecision(
                level=0, load_frac=0.0, effective_ms=0.0,
                enable_sharpening=True, dering_n_taps=5, enable_refinement=True, intentional_drops=(),
            )
        )
        self.crt = DownvoltedCRTReconstructor(self.profile.crt_cfg)

        self._cfg_c = c
        self._cfg_bb_split8 = stereo_baseband_cfg(c, luma_only=False)
        self._cfg_bb_luma = stereo_baseband_cfg(c, luma_only=True)
        self._cfg_chr_16 = stereo_split_chroma_cfg(c)

        min_tx_cand = min(
            len(compute_tx_row_list(c.height, c.grid_rows, f_p, 2, 1 << ty))
            for ty in range(c.grid_rows)
            for f_p in (0, 1)
        )
        self._min_tx_lines = max(8, min_tx_cand)

        self._raw_l = np.empty(0, dtype=np.float64)
        self._raw_r = np.empty(0, dtype=np.float64)
        self._raw_origin: int = 0
        self._aud_buf = np.empty(0, dtype=np.float64)
        self._aud_buf_l = np.empty(0, dtype=np.float64)
        self._aud_buf_r = np.empty(0, dtype=np.float64)
        self._aud_origin: int = 0
        self._aud_pos: float = 0.0
        self._pp_prev_end: float = 0.0
        self._pp_prev_slope: float = 0.0
        self._xtalk_hann_cache: Dict[int, Tuple[Any, float]] = {}

        self._build_active_mode_state(self.mid, rx_origin=0)

        self._eof: bool = False
        self._locked_initial: bool = False
        self._cur_c: int = self._start_abs
        self._v0_abs: int = self._start_abs
        self._expected_fi: int = 0
        self._pp_slot_idx: int = 0
        self._post_swap_relock: bool = False
        self._post_swap_pred: float = 0.0
        self._force_scene_cut: bool = False
        self._missed_fields: int = 0
        self._last_hdr_ok: bool = True
        self._perm_cache: Dict[Tuple[int, int], List[int]] = {}

        # Geometry mapping tables
        self._c_xp = np.arange(2 * c.cw_half, dtype=np.float64)
        self._c_xi = np.linspace(0.0, float(2 * c.cw_half - 1), c.disp_w)
        self._r_grid_map = np.minimum(c.grid_rows - 1, (np.arange(c.height, dtype=np.int64) * c.grid_rows) // c.height)
        self._c_grid_map = np.minimum(c.grid_cols - 1, (np.arange(c.disp_w, dtype=np.int64) * c.grid_cols) // c.disp_w)
        self._c_grid_tx_map = np.minimum(c.grid_cols - 1, (np.arange(c.tx_w, dtype=np.int64) * c.grid_cols) // c.tx_w)

        # Compositor state
        self._Y_base_tx = np.zeros((c.height, c.tx_w), dtype=np.float64)
        self._Y_cb_hr = np.zeros((c.height, c.disp_w), dtype=np.float64)
        self._cb_age = np.full((c.height, c.disp_w), 99, dtype=np.int32)
        self._row_has_data = np.zeros(c.height, dtype=bool)
        self._row_cb_mask = np.zeros((c.height, c.grid_cols), dtype=np.uint8)
        self._cached_valid_row = np.zeros(c.height, dtype=bool)
        self._row_fresh_age = np.full(c.height, 99, dtype=np.int32)
        self._Cb_16 = np.full((c.height, 2 * c.cw_half), 0.5, dtype=np.float64)
        self._Cr_16 = np.full((c.height, 2 * c.cw_half), 0.5, dtype=np.float64)
        self._chroma_valid = np.zeros((c.height, 4), dtype=bool)

        self._last_bitmap = [1] * (c.grid_rows * c.grid_cols)
        self._last_weave_flag: int = 0
        self._last_rgb_160: Optional[Any] = None
        self._last_rgb_480: Optional[Any] = None

        # Telemetry metrics
        self.frames_decoded: int = 0
        self.dropouts_concealed: int = 0
        self.loss_of_lock_fields: int = 0
        self.crc_checks: int = 0
        self.crc_passes: int = 0
        self.mode_counts: Dict[int, int] = {0: 0, 1: 0, 2: 0, 3: 0}
        self._mode_swaps: List[Dict[str, Any]] = []
        self._mode_frame_counts: Dict[int, int] = {}
        self._tx_rows_total: int = 0
        self._scanlines_total: int = 0
        self._scanlines_skipped: int = 0
        self._crt_tiles_total: int = 0
        self._crt_tiles_skipped: int = 0
        self._decode_ms_sum: float = 0.0
        self._crt_ms_sum: float = 0.0
        self._total_ms_sum: float = 0.0

    def _build_active_mode_state(self, mode_id: int, *, rx_origin: int) -> None:
        from .nbsc_live import _MovieFDMDemodStream

        np = self._np
        sp_signal = self._sp_signal
        c = self.cfg
        self.transport_spec = get_transport_spec(int(mode_id))
        self.mid = int(self.transport_spec.mode_id)
        self._is_varlen = bool(self.transport_spec.variable_length)
        self._extra_hdr_bytes = int(self.transport_spec.extra_hdr_bytes)
        self._cfg_bb = (
            self._cfg_bb_luma
            if self.mid == TRANSPORT_STEREO_SPLIT_YC
            else (self._cfg_c if self.mid in (TRANSPORT_MONO_BASE, TRANSPORT_MONO_DIRTY_ROW, TRANSPORT_MONO_BURST_3_1) else self._cfg_bb_split8)
        )
        self._cfg_chr = self._cfg_chr_16 if self.mid == TRANSPORT_STEREO_SPLIT_YC else self._cfg_bb

        self._fdm_demod = None
        self._pp_aud_l_ols = None
        self._pp_aud_r_ols = None
        self._pp_aud_sos = None
        if self.mid == TRANSPORT_STEREO_PINGPONG:
            self._ch_l = _ChannelSignalState(0, self._cfg_bb, np_mod=np, speed_init=self.speed_init, sr=self.sr, bb_gain=0.86)
            self._ch_r = _ChannelSignalState(1, self._cfg_bb, np_mod=np, speed_init=self.speed_init, sr=self.sr, bb_gain=0.86)
            self._ch_l.configure_chroma_interp(False)
            self._ch_r.configure_chroma_interp(False)
            aud_lp = min(6500.0, 0.55 * float(c.channel_lp_hz)) * self.speed_init
            self._pp_aud_sos = sp_signal.butter(
                4, min(0.46 * self.sr, aud_lp), btype="lowpass", fs=float(self.sr), output="sos"
            )
            self._pp_out_scale = 2.8 * (0.28 / 0.50)
        elif self.mid == TRANSPORT_STEREO_SPLIT_YC:
            self._ch_l = _ChannelSignalState(0, self._cfg_bb, np_mod=np, speed_init=self.speed_init, sr=self.sr, bb_gain=0.86)
            self._ch_r = _ChannelSignalState(1, self._cfg_chr, np_mod=np, speed_init=self.speed_init, sr=self.sr, bb_gain=1.0)
            self._ch_r.configure_chroma_interp(True)
            self._fdm_demod = _MovieFDMDemodStream(
                pilot_hz=c.pilot_hz, audio_lp_hz=c.audio_lp_hz, speed_hint=self.speed_init, sr=self.sr, np_mod=np
            )
            self._pp_aud_gain = 1.0
        elif self.mid in (TRANSPORT_MONO_BASE, TRANSPORT_MONO_DIRTY_ROW, TRANSPORT_MONO_BURST_3_1):
            self._ch_l = _ChannelSignalState(0, c, np_mod=np, speed_init=self.speed_init, sr=self.sr, bb_gain=1.0)
            self._ch_r = _ChannelSignalState(1, c, np_mod=np, speed_init=self.speed_init, sr=self.sr, bb_gain=1.0)
            self._ch_l.configure_chroma_interp(False)
            self._ch_r.configure_chroma_interp(False)
            self._fdm_demod = _MovieFDMDemodStream(
                pilot_hz=c.pilot_hz, audio_lp_hz=c.audio_lp_hz, speed_hint=self.speed_init, sr=self.sr, np_mod=np
            )
            self._pp_aud_gain = 1.0
        else:
            self._ch_l = _ChannelSignalState(0, c, np_mod=np, speed_init=self.speed_init, sr=self.sr, bb_gain=1.0)
            self._ch_r = _ChannelSignalState(1, self._cfg_bb, np_mod=np, speed_init=self.speed_init, sr=self.sr, bb_gain=0.86)
            self._ch_l.configure_chroma_interp(False)
            self._ch_r.configure_chroma_interp(False)
            self._fdm_demod = _MovieFDMDemodStream(
                pilot_hz=c.pilot_hz, audio_lp_hz=c.audio_lp_hz, speed_hint=self.speed_init, sr=self.sr, np_mod=np
            )
            self._pp_aud_gain = 1.0

        self._ch_l.rx_origin = int(rx_origin)
        self._ch_r.rx_origin = int(rx_origin)
        self._aud_origin = int(rx_origin)
        self._aud_buf = np.empty(0, dtype=np.float64)
        self._aud_buf_l = np.empty(0, dtype=np.float64)
        self._aud_buf_r = np.empty(0, dtype=np.float64)
        self._xtalk_alpha = 0.0
        self._xtalk_z = 0.0j
        self._xtalk_p = 0.0
        self._xtalk_n = 0
        self._xtalk_sample_pos = max(0, int(rx_origin) - self._start_abs)

        self._full_slot_samples = stereo_slot_samples(self.mid, c, c.lines_per_field)
        min_l = c.lines_per_field if (not self._is_varlen) else self._min_tx_lines
        self._min_slot_samples = stereo_slot_samples(self.mid, c, min_l)
        self._expected_slot_samples = float(self._full_slot_samples)
        self._est_period = float(self._full_slot_samples) / self.speed_init
        self._need_payload = int(0.88 * float(self._min_slot_samples) / self.speed_init)

    def _extract_pingpong_slot_audio(
        self,
        n_out: int,
        active_vid_ch: int,
        *,
        slot_start_abs: Optional[int] = None,
        max_end_abs: Optional[int] = None,
    ) -> bytes:
        """Per-slot bandpass extraction with margin excision & C1 Hermite continuity (zero V-Sync/H-Sync smear)."""
        np = self._np
        sp_signal = self._sp_signal
        eff_spd = max(0.75, min(1.30, float(self.speed_ratio)))
        step_in = float(n_out) / eff_spd
        s_anchor = float(slot_start_abs) if slot_start_abs is not None else float(self._aud_pos)
        self._aud_pos = s_anchor + step_in
        if n_out <= 0:
            return b""

        raw_aud = self._raw_r if (active_vid_ch == 0) else self._raw_l
        n_raw = len(raw_aud)
        raw_end = self._raw_origin + n_raw
        if n_raw < 4 or float(raw_end) - s_anchor < 2.0:
            self._pp_prev_end = 0.0
            self._pp_prev_slope = 0.0
            return b"\x00\x00" * n_out

        src_pos = s_anchor + np.arange(n_out, dtype=np.float64) / eff_spd
        hi_lim = float(raw_end - 1) if max_end_abs is None else min(float(raw_end - 1), float(max(self._raw_origin, max_end_abs - 1)))
        rel = np.clip(src_pos - float(self._raw_origin), 0.0, max(0.0, hi_lim - float(self._raw_origin)))
        raw_resamp = np.interp(rel, np.arange(n_raw, dtype=np.float64), raw_aud)
        over = src_pos > float(raw_end - 1)
        if np.any(over):
            raw_resamp = np.where(over, 0.0, raw_resamp)

        m_head = min(20, max(0, (n_out - 48) // 4))
        m_tail = min(16, max(0, (n_out - 48) // 4))
        n_mid = n_out - m_head - m_tail
        seg = np.empty(n_out, dtype=np.float64)
        if n_mid >= 36 and self._pp_aud_sos is not None:
            mid = sp_signal.sosfiltfilt(self._pp_aud_sos, raw_resamp[m_head : n_out - m_tail]) * float(self._pp_out_scale)
            abs_m = np.abs(mid)
            sat = abs_m > 0.85
            if np.any(sat):
                mid = np.where(sat, np.sign(mid) * (0.85 + 0.12 * np.tanh((abs_m - 0.85) / 0.12)), mid)
            seg[m_head : n_out - m_tail] = mid
            if m_head > 0:
                p0 = float(self._pp_prev_end)
                m0 = float(self._pp_prev_slope) * float(m_head + 1)
                p1 = float(mid[0])
                m1 = float(mid[1] - mid[0]) * float(m_head + 1)
                u = (np.arange(m_head, dtype=np.float64) + 1.0) / float(m_head + 1)
                u2 = u * u
                u3 = u2 * u
                h00 = 2.0 * u3 - 3.0 * u2 + 1.0
                h10 = u3 - 2.0 * u2 + u
                h01 = -2.0 * u3 + 3.0 * u2
                h11 = u3 - u2
                seg[:m_head] = np.clip(h00 * p0 + h10 * m0 + h01 * p1 + h11 * m1, -0.97, 0.97)
            if m_tail > 0:
                slope_e = float(mid[-1] - mid[-2])
                k = np.arange(1, m_tail + 1, dtype=np.float64)
                tail_v = float(mid[-1]) + slope_e * k * np.exp(-k / max(1.0, 0.6 * float(m_tail)))
                seg[n_out - m_tail :] = np.clip(tail_v, -0.97, 0.97)
        else:
            seg[:] = np.clip(raw_resamp * float(self._pp_out_scale), -0.97, 0.97)

        if n_out >= 2:
            self._pp_prev_end = float(seg[-1])
            self._pp_prev_slope = float(seg[-1] - seg[-2])
        elif n_out == 1:
            self._pp_prev_end = float(seg[-1])
            self._pp_prev_slope = 0.0
        return np.clip(np.round(seg * 32767.0), -32767, 32767).astype("<i2").tobytes()

    def _slice_clean_preswap_audio(
        self,
        from_mode: int,
        n_out: int,
        t_after_abs: int,
        *,
        active_vid_ch: int = 0,
        slot_start_abs: Optional[int] = None,
    ) -> bytes:
        """Extract exact pre-swap audio up to `t_after_abs` without post-swap V-Sync bleed."""
        np = self._np
        c = self.cfg
        if int(from_mode) == TRANSPORT_STEREO_PINGPONG:
            return self._extract_pingpong_slot_audio(
                n_out, active_vid_ch, slot_start_abs=slot_start_abs, max_end_abs=t_after_abs
            )

        eff_spd = max(0.75, min(1.30, float(self.speed_ratio)))
        step_in = float(n_out) / eff_spd
        w_lo_abs = max(self._raw_origin, int(self._aud_pos) - 2048)
        raw_end = self._raw_origin + min(len(self._raw_l), len(self._raw_r))
        w_hi_abs = min(raw_end, max(w_lo_abs + 64, int(t_after_abs)))
        s0 = w_lo_abs - self._raw_origin
        s1 = w_hi_abs - self._raw_origin
        if s1 - s0 < 64:
            return self._slice_audio_pcm(n_out, active_vid_ch=active_vid_ch, slot_start_abs=slot_start_abs)

        from .nbsc_live import _MovieFDMDemodStream

        fdm_raw = (self._raw_r[s0:s1] if int(from_mode) == TRANSPORT_STEREO_SPLIT_YC else self._raw_l[s0:s1]).astype(
            np.float64
        )
        tmp_demod = _MovieFDMDemodStream(
            pilot_hz=c.pilot_hz, audio_lp_hz=c.audio_lp_hz, speed_hint=self.speed_init, sr=self.sr, np_mod=np
        )
        _, a1 = tmp_demod.process_np(fdm_raw)
        _, a2 = tmp_demod.flush_np()
        aud_seg = (
            np.concatenate([np.asarray(a1, dtype=np.float64), np.asarray(a2, dtype=np.float64)])
            if (len(a1) > 0 or len(a2) > 0)
            else np.zeros(len(fdm_raw), dtype=np.float64)
        )
        taper = min(48, len(aud_seg) // 4)
        if taper >= 2:
            ramp = 0.5 * (1.0 + np.cos(math.pi * np.arange(taper, dtype=np.float64) / float(taper - 1)))
            aud_seg[-taper:] *= ramp

        src_pos = self._aud_pos + np.arange(n_out, dtype=np.float64) / eff_spd
        rel = np.clip(src_pos - float(w_lo_abs), 0.0, float(max(0, len(aud_seg) - 1)))
        seg = np.interp(rel, np.arange(len(aud_seg), dtype=np.float64), aud_seg)
        over = src_pos > float(w_lo_abs + len(aud_seg) - 1)
        if np.any(over):
            seg = np.where(over, 0.0, seg)
        if len(seg) >= 2:
            self._pp_prev_end = float(seg[-1])
            self._pp_prev_slope = float(seg[-1] - seg[-2])
        self._aud_pos += step_in
        return np.clip(np.round(seg * 32767.0), -32767, 32767).astype("<i2").tobytes()

    def _reconfigure_active_mode(self, next_mode: int, t_after_abs: int) -> None:
        np = self._np
        r0 = max(self._raw_origin, int(t_after_abs) - 1536)
        self._build_active_mode_state(int(next_mode), rx_origin=r0)
        if self._aud_pos < float(r0):
            self._aud_pos = float(r0)
        ch_pri = self._primary_ch(0)
        self._pp_slot_idx = 0
        self._expected_fi = 0
        self._cur_c = int(t_after_abs)
        self._post_swap_relock = True
        self._post_swap_pred = float(t_after_abs) + float(ch_pri.vs_len_s // 2)
        self._force_scene_cut = True

        s_off = max(0, r0 - self._raw_origin)
        n_rep = min(len(self._raw_l), len(self._raw_r)) - s_off
        if n_rep > 0:
            raw_l_sub = self._raw_l[s_off : s_off + n_rep].copy()
            raw_r_sub = self._raw_r[s_off : s_off + n_rep].copy()
            pre_z = max(0, min(n_rep, int(t_after_abs) - r0))
            if pre_z > 0:
                raw_l_sub[:pre_z] = 0.0
                raw_r_sub[:pre_z] = 0.0
            pos = 0
            while pos < n_rep:
                end = min(n_rep, pos + 8192)
                self._push_active_demod(raw_l_sub[pos:end], raw_r_sub[pos:end])
                pos = end
        if self._eof:
            self._flush_active_demod()

    @property
    def signal_lost(self) -> bool:
        if self.allow_continuous_freewheel:
            return False
        return bool(self._missed_fields >= 45)

    @property
    def has_sync_lock(self) -> bool:
        return bool(self._locked_initial and self._missed_fields == 0)

    def set_allow_continuous_freewheel(self, enabled: bool) -> None:
        self.allow_continuous_freewheel = bool(enabled)

    def set_crt_enabled(self, enabled: bool) -> None:
        self._enable_crt = bool(enabled)

    def _get_perm(self, n_tx: int, pref: int) -> List[int]:
        key = (int(n_tx), int(pref))
        p = self._perm_cache.get(key)
        if p is None:
            p = build_interleave_perm(int(n_tx), safe_interleave_stride(int(n_tx), int(pref)))
            self._perm_cache[key] = p
        return p

    def _slice_audio_pcm(
        self, n_out: int, *, active_vid_ch: int = 0, slot_start_abs: Optional[int] = None
    ) -> bytes:
        np = self._np
        if self.mid == TRANSPORT_STEREO_PINGPONG:
            return self._extract_pingpong_slot_audio(n_out, active_vid_ch, slot_start_abs=slot_start_abs)

        eff_spd = max(0.75, min(1.30, float(self.speed_ratio)))
        step_in = float(n_out) / eff_spd
        aud_end = self._aud_origin + len(self._aud_buf)
        avail = float(aud_end) - self._aud_pos
        if len(self._aud_buf) >= 2 and avail >= 2.0:
            src_pos = self._aud_pos + np.arange(n_out, dtype=np.float64) / eff_spd
            rel = np.clip(src_pos - float(self._aud_origin), 0.0, float(max(0, len(self._aud_buf) - 1)))
            xp = np.arange(len(self._aud_buf), dtype=np.float64)
            seg = np.interp(rel, xp, self._aud_buf)
            over = src_pos > float(aud_end - 1)
            if np.any(over):
                seg = np.where(over, 0.0, seg)
            if len(seg) >= 2:
                self._pp_prev_end = float(seg[-1])
                self._pp_prev_slope = float(seg[-1] - seg[-2])
            pcm = np.clip(np.round(seg * 32767.0), -32767, 32767).astype("<i2").tobytes()
        else:
            self._pp_prev_end = 0.0
            self._pp_prev_slope = 0.0
            pcm = b"\x00\x00" * n_out
        self._aud_pos += step_in
        keep_a = max(self._aud_origin, int(self._aud_pos) - 2048)
        del_a = keep_a - self._aud_origin
        if del_a >= 4096 and del_a <= len(self._aud_buf):
            self._aud_buf = self._aud_buf[del_a:].copy()
            self._aud_origin = keep_a
        return pcm

    def _trim_rx(self, consumed_vs: int) -> None:
        base_orig = (
            self._ch_l.rx_origin
            if self.mid in (TRANSPORT_MONO_BASE, TRANSPORT_MONO_DIRTY_ROW, TRANSPORT_MONO_BURST_3_1)
            else min(self._ch_l.rx_origin, self._ch_r.rx_origin)
        )
        keep_g = max(
            base_orig,
            min(self._cur_c - int(0.65 * self._est_period), int(consumed_vs) - int(0.30 * self._est_period)),
        )
        self._ch_l.trim(keep_g)
        if self.mid not in (TRANSPORT_MONO_BASE, TRANSPORT_MONO_DIRTY_ROW, TRANSPORT_MONO_BURST_3_1):
            self._ch_r.trim(keep_g)
        keep_raw = max(self._raw_origin, min(keep_g, int(self._aud_pos) - 2048) - 4096)
        del_raw = keep_raw - self._raw_origin
        if del_raw >= 8192 and del_raw <= min(len(self._raw_l), len(self._raw_r)):
            self._raw_l = self._raw_l[del_raw:].copy()
            self._raw_r = self._raw_r[del_raw:].copy()
            self._raw_origin = keep_raw

    def _emit_held_field(self, vs_c: int, fi: int, hdr_ok: bool) -> NBSCVideoFrame:
        np = self._np
        c = self.cfg
        self._missed_fields += 1
        self.loss_of_lock_fields += 1
        self.dropouts_concealed += c.lines_per_field
        self._row_fresh_age.fill(99)

        rgb_160 = self._last_rgb_160 if self._last_rgb_160 is not None else np.zeros((c.height, c.disp_w, 3), dtype=np.uint8)
        if self._enable_crt:
            rgb_out = self._last_rgb_480 if self._last_rgb_480 is not None else np.zeros((self.crt.out_h, self.crt.out_w, 3), dtype=np.uint8)
        else:
            rgb_out = rgb_160
        out_h, out_w = rgb_out.shape[:2]
        field_rows = tuple(range(fi, c.height, c.interlace))
        f_idx = self.frames_decoded
        self.frames_decoded += 1
        self.mode_counts[0] = self.mode_counts.get(0, 0) + 1
        n_exp = int(round(self._expected_slot_samples))
        self._last_hdr_ok = False
        v_ch_held = (self._pp_slot_idx % 2) if self.mid == TRANSPORT_STEREO_PINGPONG else 0
        if self.mid == TRANSPORT_STEREO_PINGPONG:
            self._pp_slot_idx += 1
        ch_held = self._ch_l if (v_ch_held == 0 or self.mid != TRANSPORT_STEREO_PINGPONG) else self._ch_r
        s_held = max(0, int(vs_c) - ch_held.vs_len_s // 2) if self.mid == TRANSPORT_STEREO_PINGPONG else None
        pcm = self._slice_audio_pcm(n_exp, active_vid_ch=v_ch_held, slot_start_abs=s_held)
        eff_fps = float(self.sr) / float(max(1, n_exp))
        meta = {
            "frame_idx": int(f_idx),
            "field_idx": int(fi),
            "profile_id": int(self.profile.profile_id),
            "weave_pattern": int(self.weave_pattern),
            "weave_flag": int(self._last_weave_flag),
            "frame_mode": 0,
            "scene_cut": False,
            "header_crc_ok": bool(hdr_ok),
            "loss_of_lock": True,
            "dropped_rows": field_rows,
            "grid_cols": int(c.grid_cols),
            "grid_rows": int(c.grid_rows),
            "n_tiles": int(c.n_tiles),
            "bitmap": tuple(int(b) for b in self._last_bitmap),
            "interlace_step": int(c.interlace),
            "band_tx_mask": (1 << c.grid_rows) - 1,
            "tx_lines_count": int(len(field_rows)),
            "field_samples_actual": int(n_exp),
            "sample_rate": int(self.sr),
            "transport_mode": int(self.mid),
            "channels": 2,
            "variable_fps": True,
        }
        self._cur_c = int(vs_c)
        self._expected_fi = (fi + 1) % max(1, c.interlace)
        self._trim_rx(vs_c)
        return NBSCVideoFrame(
            rgb_bytes=rgb_out.tobytes(),
            width=int(out_w),
            height=int(out_h),
            frame_index=int(f_idx),
            field_index=int(fi),
            fps=float(eff_fps),
            speed_ratio=float(self.speed_ratio),
            dropouts_concealed=int(c.lines_per_field),
            decode_ms=0.0,
            capture_ts=time.monotonic(),
            vitc_recovered=False,
            audio_pcm_48k=pcm,
            weave_pattern=int(self.weave_pattern),
            weave_flag=int(self._last_weave_flag),
            movie_v2_meta=meta,
        )

    def _track_channel_prefix_and_header(
        self,
        ch: _ChannelSignalState,
        vs_c: int,
        *,
        has_header: bool,
        max_len_samps: int,
        extra_hdr_bytes: int = 2,
    ) -> Optional[Dict[str, Any]]:
        np = self._np
        cc = ch.cfg
        rx_end = ch.rx_origin + len(ch.rx_buf)
        spd = max(0.75, min(1.30, self.speed_ratio))
        f_lo = max(ch.rx_origin, int(vs_c) - int(0.08 * max_len_samps / spd))
        f_hi = min(rx_end, int(vs_c) + int(1.18 * max_len_samps / spd))
        if f_hi - f_lo < cc.nom_line:
            return None
        field_seg = ch.rx_buf[f_lo - ch.rx_origin : f_hi - ch.rx_origin]
        corr_h = np.correlate(field_seg, ch.sync_p, mode="same")
        n_f = len(field_seg)
        ch.ewma_dc[0] = None
        ch.ewma_dc[1] = None
        nom_str = float(cc.nom_line) / self.speed_init
        ch.est_stride = max(0.88 * nom_str, min(1.12 * nom_str, ch.est_stride))
        hdr_s_eff = (int(cc.hdr_samples) + 8 * int(extra_hdr_bytes) * int(cc.hdr_spb)) if has_header else 0
        l0_est = int(round((vs_c - f_lo) + (cc.vs_samples // 2 + hdr_s_eff + cc.hs // 2) / self.speed_init))
        pad_s = max(18, int(0.32 * ch.est_stride))
        lo0 = max(0, l0_est - pad_s)
        hi0 = min(n_f - 1, l0_est + pad_s)
        if hi0 <= lo0 + 2:
            return None
        p0_idx = lo0 + int(np.argmax(corr_h[lo0:hi0]))
        tracked: List[float] = [hsync_phase_refine(field_seg, corr_h, p0_idx, np_mod=np)]
        h_peak = float(corr_h[p0_idx])
        half_w = max(4, min(int(0.14 * ch.est_stride), int(round(0.65 * ch.hs_eff))))

        # Fast dual-copy 0xA7 Mode-Swap check before tail line tracking
        if has_header and cc.hdr_samples > 0:
            sw_hdr_len = int(cc.hdr_samples + 16 * cc.hdr_spb)
            sw_spd = max(0.75, min(1.30, float(self.speed_ratio)))
            c1_vs_s0 = float(vs_c - f_lo) + (float(cc.vs_samples) / 2.0) / sw_spd
            for sw_s0 in (
                c1_vs_s0,
                tracked[0] - (float(cc.hs) / 2.0 + float(sw_hdr_len)) / sw_spd,
                tracked[0] + (float(cc.hs) / 2.0) / sw_spd,
            ):
                if -4.0 <= sw_s0 and (sw_s0 + float(sw_hdr_len) / sw_spd) < float(n_f + 4):
                    s_idx_sw = np.clip(
                        sw_s0 + np.arange(sw_hdr_len, dtype=np.float64) / sw_spd,
                        0.0,
                        float(n_f - 1),
                    )
                    hw_sw = cubic_interp_1d_numpy(field_seg, s_idx_sw)
                    d_sw, ok_sw = decode_sketchy_header_wave(
                        hw_sw, cc, extra_hdr_bytes=2, allow_modeswap=True, np_mod=np
                    )
                    if ok_sw and d_sw is not None and d_sw.get("is_mode_swap"):
                        return {
                            "ch": ch,
                            "mode_swap": d_sw,
                            "hdr_dec": d_sw,
                            "hdr_ok": True,
                        }

        def _extend(target_len: int) -> None:
            for _ in range(len(tracked), target_len):
                pred = tracked[-1] + ch.est_stride
                lo = max(0, int(round(pred)) - half_w)
                hi = min(n_f - 1, int(round(pred)) + half_w + 1)
                if hi > lo:
                    bl = lo + int(np.argmax(corr_h[lo:hi]))
                    if corr_h[bl] >= 0.22 * max(0.5, h_peak):
                        pk = hsync_phase_refine(field_seg, corr_h, bl, np_mod=np)
                        sd = pk - tracked[-1]
                        if 0.85 * nom_str <= sd <= 1.15 * nom_str:
                            ch.est_stride = 0.78 * ch.est_stride + 0.22 * sd
                        tracked.append(pk)
                    else:
                        tracked.append(pred)
                else:
                    tracked.append(pred)

        hdr_dec = None
        hdr_ok = False
        slot_start_exact = float(int(vs_c) - ch.vs_len_s // 2)
        if has_header:
            _extend(min(6, self._min_tx_lines) + 1)
            if len(tracked) >= 7:
                tracked[:] = detrended_phase_smooth(tracked, np_mod=np)
            str_pf = (
                max(
                    0.85 * ch.est_stride,
                    min(1.15 * ch.est_stride, (tracked[-1] - tracked[0]) / float(max(1, len(tracked) - 1))),
                )
                if len(tracked) > 1
                else ch.est_stride
            )
            sr_pf = float(cc.nom_line) / str_pf
            l0_start = tracked[0] - (cc.hs / 2.0) / sr_pf
            hdr_s0 = l0_start - float(hdr_s_eff) / sr_pf
            slot_start_exact = float(f_lo) + hdr_s0 - float(cc.vs_samples) / sr_pf
            h_idx = np.clip(hdr_s0 + np.arange(hdr_s_eff, dtype=np.float64) / sr_pf, 0.0, float(n_f - 1))
            h_wave = cubic_interp_1d_numpy(field_seg, h_idx)
            hdr_dec, hdr_ok = decode_sketchy_header_wave(
                h_wave, cc, extra_hdr_bytes=int(extra_hdr_bytes), np_mod=np
            )

        return {
            "ch": ch,
            "field_seg": field_seg,
            "corr_h": corr_h,
            "n_f": n_f,
            "tracked": tracked,
            "extend_fn": _extend,
            "hdr_dec": hdr_dec,
            "hdr_ok": bool(hdr_ok),
            "slot_start_exact": slot_start_exact,
        }

    def _decode_channel_lines(
        self,
        prep: Dict[str, Any],
        tx_rows: Sequence[int],
        perm: Sequence[int],
        row_band_frozen_warm: Any,
        mv_bool: Any,
        cb_phase: int,
        chroma_mode: str,
        fresh_row: Any,
        dropped_rows: List[int],
        fresh_y80_by_row: Dict[int, Tuple[int, Any]],
    ) -> int:
        """Finish H-Sync tracking, TBC resample, de-ring, DOC, and return `n_valid_slots`."""
        np = self._np
        ch: _ChannelSignalState = prep["ch"]
        cc = ch.cfg
        n_tx = len(tx_rows)
        if n_tx <= 0:
            return 0
        tracked: List[float] = prep["tracked"]
        prep["extend_fn"](n_tx + 1)
        if len(tracked) >= 7:
            tracked = detrended_phase_smooth(tracked, np_mod=np)

        field_seg = prep["field_seg"]
        n_f = prep["n_f"]
        slot_l_tbc: List[Optional[Any]] = [None] * n_tx
        valid_waves: List[Any] = []
        for slot_t in range(n_tx):
            c0, c1 = tracked[slot_t], tracked[slot_t + 1]
            stride = max(0.80 * ch.est_stride, min(1.22 * ch.est_stride, c1 - c0))
            sr_t = float(cc.nom_line) / stride
            ls = c0 - (cc.hs / 2.0) / sr_t
            if ls < 0.0 or ls + stride >= float(n_f - 1):
                continue
            s_idx = ls + ch.line_off_np / sr_t
            lt = cubic_interp_1d_numpy(field_seg, s_idx)
            slot_l_tbc[slot_t] = lt
            if not row_band_frozen_warm[int(tx_rows[perm[slot_t]])]:
                valid_waves.append(lt)
        if not valid_waves:
            valid_waves = [lt for lt in slot_l_tbc if lt is not None]

        active_n_taps = self._dec_decision.dering_n_taps
        field_taps = (
            estimate_scanline_step_taps(
                valid_waves, cc.hs, cc.porch, prev_taps=ch.ewma_step_taps, n_taps=active_n_taps
            )
            if len(valid_waves) >= 4
            else (ch.ewma_step_taps or (0.0,) * active_n_taps)
        )
        if field_taps and field_taps[0] > 0.005:
            ch.ewma_step_taps = field_taps

        do_luma = (cc.act_y > 0) and (chroma_mode != "chroma16")
        do_chroma = (cc.act_c > 0) and (chroma_mode != "luma_only")

        slot_cleaned: List[Optional[Any]] = [None] * n_tx
        slot_vb = [0.0] * n_tx
        slot_vw = [0.0] * n_tx
        slot_span = [0.0] * n_tx
        slot_drop = [False] * n_tx
        slot_skipped = [False] * n_tx
        med_ref_pos_0 = float(np.median(ch.span_hist_pos[-30:])) if len(ch.span_hist_pos) >= 6 else 1.10
        med_ref_neg_0 = float(np.median(ch.span_hist_neg[-30:])) if len(ch.span_hist_neg) >= 6 else 1.10

        for slot_t in range(n_tx):
            r_abs = int(tx_rows[perm[slot_t]])
            lt = slot_l_tbc[slot_t]
            if lt is None:
                slot_drop[slot_t] = True
                continue
            vb0, vw0 = measure_porch_pair_stdlib(lt, cc.hs, cc.porch)
            raw_sp = vw0 - vb0
            self._scanlines_total += 1
            med_ref_0 = med_ref_pos_0 if (slot_t % 2 == 0) else med_ref_neg_0
            if (
                self._early_exit
                and row_band_frozen_warm[r_abs]
                and abs(raw_sp) >= max(0.88, cc.doc_span_ratio + 0.08) * max(med_ref_0, 0.14)
            ):
                slot_vb[slot_t], slot_vw[slot_t], slot_span[slot_t] = vb0, vw0, raw_sp
                slot_skipped[slot_t] = True
                self._scanlines_skipped += 1
                continue
            taps_use = field_taps[:active_n_taps] if field_taps else None
            if taps_use and taps_use[0] > 0.005 and abs(raw_sp) >= 0.14:
                lc, vb_c, vw_c = dering_scanline_multitap_numpy(
                    lt, cc.hs, cc.porch, cc.act_y, cc.act_c, vb0, vw0, taps_use,
                    do_luma=do_luma, do_chroma=do_chroma, pal_end_zero=False,
                )
            else:
                lc, vb_c, vw_c = lt, vb0, vw0
            slot_cleaned[slot_t], slot_vb[slot_t], slot_vw[slot_t] = lc, vb_c, vw_c
            slot_span[slot_t] = vw_c - vb_c

        good_pos = [abs(slot_span[t]) for t in range(0, n_tx, 2) if (not slot_skipped[t]) and abs(slot_span[t]) >= 0.14]
        good_neg = [abs(slot_span[t]) for t in range(1, n_tx, 2) if (not slot_skipped[t]) and abs(slot_span[t]) >= 0.14]
        good_all = good_pos + good_neg
        field_med = float(np.median(good_all)) if good_all else (float(np.median(ch.span_hist[-60:])) if ch.span_hist else 1.10)
        med_ref_pos = float(np.median(ch.span_hist_pos[-30:])) if len(ch.span_hist_pos) >= 6 else (float(np.median(good_pos)) if good_pos else field_med)
        med_ref_neg = float(np.median(ch.span_hist_neg[-30:])) if len(ch.span_hist_neg) >= 6 else (float(np.median(good_neg)) if good_neg else field_med)

        for slot_t in range(n_tx):
            if slot_skipped[slot_t]:
                continue
            ref_t = med_ref_pos if (slot_t % 2 == 0) else med_ref_neg
            if abs(slot_span[slot_t]) < cc.doc_span_ratio * max(ref_t, 0.14):
                slot_drop[slot_t] = True
        if cc.doc_burst_edge_dilate:
            base_drops = list(slot_drop)
            t_i = 0
            while t_i < n_tx:
                if not base_drops[t_i]:
                    t_i += 1
                    continue
                t_j = t_i
                while t_j + 1 < n_tx and base_drops[t_j + 1]:
                    t_j += 1
                run_len = t_j - t_i + 1
                rad = 2 if run_len >= 3 else 1
                for off in range(1, rad + 1):
                    for nb in (t_i - off, t_j + off):
                        if 0 <= nb < n_tx and not base_drops[nb]:
                            ref_nb = med_ref_pos if (nb % 2 == 0) else med_ref_neg
                            if run_len >= 2 or abs(slot_span[nb]) < cc.doc_edge_neighbor_ratio * max(ref_nb, 0.14):
                                slot_drop[nb] = True
                t_i = t_j + 1

        n_valid = sum(1 for d in slot_drop if not d)
        if n_valid < max(2, int(0.25 * n_tx)):
            return 0

        ys0 = cc.hs + 2 * cc.porch
        ye0 = ys0 + (cc.act_y if do_luma else 0)
        p_mid = float(cc.hs + cc.porch)
        u_y = (np.arange(ys0, ye0, dtype=np.float64) - p_mid) / float(cc.nom_line) if do_luma else None
        u_c = (np.arange(ye0, ye0 + cc.act_c, dtype=np.float64) - p_mid) / float(cc.nom_line) if do_chroma else None
        slot_dc_raw = [0.5 * (slot_vb[t] + slot_vw[t]) for t in range(n_tx)]
        chroma_fresh_pol: List[Tuple[int, int, slice, bool, Any]] = []
        ch_y80_by_row: Dict[int, Tuple[int, Any]] = {}

        for slot_t in range(n_tx):
            r_abs = int(tx_rows[perm[slot_t]])
            if slot_drop[slot_t]:
                if r_abs not in dropped_rows:
                    dropped_rows.append(r_abs)
                self._row_cb_mask[r_abs, :] = 0
                continue
            if slot_skipped[slot_t] and slot_cleaned[slot_t] is None:
                self._Y_base_tx[r_abs] = self._Y_cb_hr[r_abs, cb_phase::2]
                self._cached_valid_row[r_abs] = True
                continue
            if slot_cleaned[slot_t] is None:
                if r_abs not in dropped_rows:
                    dropped_rows.append(r_abs)
                self._row_cb_mask[r_abs, :] = 0
                continue

            sp_abs = abs(slot_span[slot_t])
            ch.span_hist.append(sp_abs)
            if len(ch.span_hist) > 120:
                del ch.span_hist[:-60]
            if slot_t % 2 == 0:
                ch.span_hist_pos.append(sp_abs)
                if len(ch.span_hist_pos) > 60:
                    del ch.span_hist_pos[:-30]
                ref_t = med_ref_pos
            else:
                ch.span_hist_neg.append(sp_abs)
                if len(ch.span_hist_neg) > 60:
                    del ch.span_hist_neg[:-30]
                ref_t = med_ref_neg
            vb_eff, vw_eff, sp_eff, _ = clamp_scanline_back_porch(slot_vb[slot_t], slot_vw[slot_t], ref_t, ch.ewma_dc)

            slope_dc = 0.0
            if (slot_t + 1 < n_tx) and (not slot_drop[slot_t + 1]) and (slot_l_tbc[slot_t + 1] is not None):
                slope_dc = slot_dc_raw[slot_t + 1] - slot_dc_raw[slot_t]
            elif (slot_t > 0) and (not slot_drop[slot_t - 1]) and (slot_l_tbc[slot_t - 1] is not None):
                slope_dc = 0.5 * (slot_dc_raw[slot_t] - slot_dc_raw[slot_t - 1])
            slope_dc = max(-0.18, min(0.18, float(slope_dc)))

            lc = slot_cleaned[slot_t]
            if do_luma:
                y_seg = lc[ys0:ye0] - (0.75 * slope_dc) * u_y
                y_act = np.clip((y_seg - vb_eff) / sp_eff, 0.0, 1.0)
                y_80 = apply_shadow_floor_toe_numpy(np.interp(ch.yx_dec_dst, ch.yx_dec_src, y_act), np)
                ch_y80_by_row[r_abs] = (int(slot_t & 1), y_80)
                fresh_row[r_abs] = True
                self._row_has_data[r_abs] = True
                ty = self._r_grid_map[r_abs]
                for tx in range(self.cfg.grid_cols):
                    if mv_bool[ty, tx]:
                        self._row_cb_mask[r_abs, tx] = 3
                    else:
                        self._row_cb_mask[r_abs, tx] |= 1 << cb_phase

            if do_chroma:
                pol_t = 1.0 if (slot_t % 2 == 0) else -1.0
                c_pol = 1.0 if ((r_abs // 8) % 2 == 1) else -1.0
                c_same_pol = (c_pol * pol_t) > 0.0
                c_act = lc[ye0 : ye0 + cc.act_c] - (0.75 * slope_dc) * u_c
                c_s = (
                    np.clip((c_act - vb_eff) / sp_eff, 0.0, 1.0)
                    if c_same_pol
                    else np.clip((vw_eff - c_act) / sp_eff, 0.0, 1.0)
                )
                c_active = c_s[:-1] if cc.act_c >= 6 else c_s
                c_vec = np.interp(ch.cx_dec_dst, ch.cx_dec_src, c_active)
                if chroma_mode == "chroma16":
                    if (r_abs // 2) % 2 == 0:
                        self._Cb_16[r_abs, :] = c_vec
                        self._chroma_valid[r_abs, 0] = True
                        self._chroma_valid[r_abs, 1] = True
                        chroma_fresh_pol.append((r_abs, 0, slice(0, 2 * cc.cw_half), bool(c_same_pol), c_vec.copy()))
                    else:
                        self._Cr_16[r_abs, :] = c_vec
                        self._chroma_valid[r_abs, 2] = True
                        self._chroma_valid[r_abs, 3] = True
                        chroma_fresh_pol.append((r_abs, 2, slice(0, 2 * cc.cw_half), bool(c_same_pol), c_vec.copy()))
                else:
                    c_mode = (r_abs // 2) % 4
                    if c_mode == 0:
                        self._Cb_16[r_abs, : cc.cw_half] = c_vec
                        self._chroma_valid[r_abs, 0] = True
                        chroma_fresh_pol.append((r_abs, 0, slice(0, cc.cw_half), bool(c_same_pol), c_vec.copy()))
                    elif c_mode == 1:
                        self._Cb_16[r_abs, cc.cw_half :] = c_vec
                        self._chroma_valid[r_abs, 1] = True
                        chroma_fresh_pol.append((r_abs, 1, slice(cc.cw_half, 2 * cc.cw_half), bool(c_same_pol), c_vec.copy()))
                    elif c_mode == 2:
                        self._Cr_16[r_abs, : cc.cw_half] = c_vec
                        self._chroma_valid[r_abs, 2] = True
                        chroma_fresh_pol.append((r_abs, 2, slice(0, cc.cw_half), bool(c_same_pol), c_vec.copy()))
                    else:
                        self._Cr_16[r_abs, cc.cw_half :] = c_vec
                        self._chroma_valid[r_abs, 3] = True
                        chroma_fresh_pol.append((r_abs, 3, slice(cc.cw_half, 2 * cc.cw_half), bool(c_same_pol), c_vec.copy()))

        if len(chroma_fresh_pol) >= 4:
            by_vc: Dict[int, Dict[int, Tuple[bool, Any, slice]]] = {}
            for r_a, v_c, sl_c, same_p, vec_c in chroma_fresh_pol:
                by_vc.setdefault(v_c, {})[r_a] = (same_p, vec_c, sl_c)
            c_diffs: List[Any] = []
            for rmap in by_vc.values():
                rs = sorted(rmap.keys())
                for r_a, r_b in zip(rs[:-1], rs[1:]):
                    sa, va, _ = rmap[r_a]
                    sb, vb, _ = rmap[r_b]
                    if sa != sb:
                        d_c = (va - vb) if sa else (vb - va)
                        cm = np.abs(d_c) < 0.06
                        if np.any(cm):
                            c_diffs.append(d_c[cm])
            if c_diffs:
                flat_cd = np.concatenate(c_diffs)
                c_bias = float(np.clip(np.median(flat_cd), -0.03, 0.03)) if len(flat_cd) >= 8 else 0.0
                if abs(c_bias) > 1e-6:
                    for r_a, v_c, sl_c, same_p, vec_c in chroma_fresh_pol:
                        adj = (-0.5 * c_bias) if same_p else (0.5 * c_bias)
                        arr_t = self._Cb_16 if v_c < 2 else self._Cr_16
                        arr_t[r_a, sl_c] = np.clip(vec_c + adj, 0.0, 1.0)

        if len(ch_y80_by_row) >= 2:
            calm_diffs: List[Any] = []
            rs_y = sorted(ch_y80_by_row.keys())
            for r_a, r_b in zip(rs_y[:-1], rs_y[1:]):
                pa, ya = ch_y80_by_row[r_a]
                pb, yb = ch_y80_by_row[r_b]
                if (r_b - r_a) <= 4 and pa != pb:
                    d_ab = (ya - yb) if pa == 0 else (yb - ya)
                    calm_m = np.abs(d_ab) < 0.08
                    if np.any(calm_m):
                        calm_diffs.append(d_ab[calm_m])
            pol_bias = 0.0
            if calm_diffs:
                flat_d = np.concatenate(calm_diffs)
                if len(flat_d) >= 16:
                    pol_bias = float(np.clip(np.median(flat_d), -0.04, 0.04))
            for r_abs, (pol_bit, y_val) in ch_y80_by_row.items():
                fresh_y80_by_row[r_abs] = (
                    pol_bit,
                    np.clip(y_val - 0.5 * pol_bias, 0.0, 1.0) if pol_bit == 0 else np.clip(y_val + 0.5 * pol_bias, 0.0, 1.0),
                )
        else:
            fresh_y80_by_row.update(ch_y80_by_row)

        return n_valid

    def _find_peer_vsync(self, ch: _ChannelSignalState, approx_vs: int, fi: int) -> int:
        np = self._np
        lo = max(ch.rx_origin + ch.vs_len_s // 2, int(approx_vs) - 28)
        hi = min(ch.rx_origin + len(ch.rx_buf) - ch.vs_len_s // 2, int(approx_vs) + 28)
        if hi <= lo + 4:
            return int(approx_vs)
        met = ch.local_vsync_metrics(lo, hi, (fi,))
        if met is None:
            return int(approx_vs)
        s0_loc, fmap = met
        sc, env = fmap[int(fi)]
        obj = sc * np.clip(env / 0.15, 0.0, 1.0)
        bi = int(np.argmax(obj))
        if float(sc[bi]) >= 0.30:
            return s0_loc + bi
        return int(approx_vs)

    def _decode_one_slot(self, vs_c: int, fi: int, *, relock_cut: bool) -> Optional[NBSCVideoFrame]:
        np = self._np
        c = self.cfg
        t_f0 = time.perf_counter()
        f_seq = self.frames_decoded
        v_ch = (self._pp_slot_idx % 2) if self.mid == TRANSPORT_STEREO_PINGPONG else 0
        ch_pri = self._ch_r if (self.mid == TRANSPORT_STEREO_SPLIT_YC or (self.mid == TRANSPORT_STEREO_PINGPONG and v_ch == 1)) else self._ch_l

        if self.mid == TRANSPORT_STEREO_PINGPONG:
            prep_pri = self._track_channel_prefix_and_header(
                ch_pri, vs_c, has_header=True, max_len_samps=self._full_slot_samples, extra_hdr_bytes=2
            )
            if prep_pri is None:
                return self._emit_held_field(vs_c, fi, hdr_ok=False)
            prep_sec = None
        elif self.mid == TRANSPORT_STEREO_SPLIT_YC:
            prep_pri = self._track_channel_prefix_and_header(
                self._ch_r, vs_c, has_header=True, max_len_samps=self._full_slot_samples, extra_hdr_bytes=2
            )
            if prep_pri is None:
                return self._emit_held_field(vs_c, fi, hdr_ok=False)
            prep_sec = None
        elif self.mid in (TRANSPORT_MONO_BASE, TRANSPORT_MONO_DIRTY_ROW, TRANSPORT_MONO_BURST_3_1):
            prep_pri = self._track_channel_prefix_and_header(
                self._ch_l,
                vs_c,
                has_header=True,
                max_len_samps=self._full_slot_samples,
                extra_hdr_bytes=self._extra_hdr_bytes,
            )
            if prep_pri is None:
                return self._emit_held_field(vs_c, fi, hdr_ok=False)
            prep_sec = None
        else:
            prep_pri = self._track_channel_prefix_and_header(
                self._ch_l, vs_c, has_header=True, max_len_samps=self._full_slot_samples, extra_hdr_bytes=2
            )
            prep_sec = None

        if prep_pri is not None and prep_pri.get("mode_swap") is not None:
            sw_dec = prep_pri["mode_swap"]
            from_m = int(self.mid)
            to_m = int(sw_dec["next_mode"])
            p_samps = int(sw_dec["pause_samples"])
            sw_slot = modeswap_slot_samples(from_m, c, p_samps)
            self.crc_checks += 1
            self.crc_passes += 1
            self._missed_fields = 0
            self._last_hdr_ok = True
            self._last_bitmap = list(sw_dec["bitmap"])
            s_slot_sw = max(0, int(vs_c) - ch_pri.vs_len_s // 2)
            t_after_abs = int(
                round(
                    float(s_slot_sw)
                    + float(sw_slot) / max(0.75, min(1.30, self.speed_ratio))
                )
            )
            pcm = self._slice_clean_preswap_audio(
                from_m, sw_slot, t_after_abs, active_vid_ch=v_ch, slot_start_abs=s_slot_sw
            )
            self._reconfigure_active_mode(to_m, t_after_abs)
            self._mode_swaps.append({
                "frame_idx": int(self.frames_decoded),
                "from_mode": from_m,
                "to_mode": to_m,
                "pause_samples": p_samps,
            })
            f_idx = self.frames_decoded
            self.frames_decoded += 1
            self.mode_counts[0] = self.mode_counts.get(0, 0) + 1
            rgb_160 = self._last_rgb_160 if self._last_rgb_160 is not None else np.zeros((c.height, c.disp_w, 3), dtype=np.uint8)
            rgb_out = (
                self._last_rgb_480
                if self._last_rgb_480 is not None
                else np.zeros((self.crt.out_h, self.crt.out_w, 3), dtype=np.uint8)
            ) if self._enable_crt else rgb_160
            out_h, out_w = rgb_out.shape[:2]
            return NBSCVideoFrame(
                rgb_bytes=rgb_out.tobytes(),
                width=int(out_w),
                height=int(out_h),
                frame_index=int(f_idx),
                field_index=int(fi),
                fps=float(self.sr) / float(max(1, sw_slot)),
                speed_ratio=float(self.speed_ratio),
                dropouts_concealed=0,
                decode_ms=0.0,
                capture_ts=time.monotonic(),
                vitc_recovered=False,
                audio_pcm_48k=pcm,
                weave_pattern=int(self.weave_pattern),
                weave_flag=int(self._last_weave_flag),
                movie_v2_meta={
                    "frame_idx": int(f_idx),
                    "field_idx": int(fi),
                    "profile_id": int(self.profile.profile_id),
                    "mode_swap": True,
                    "swap_from": from_m,
                    "swap_to": to_m,
                    "pause_ms": round(float(p_samps) * 1000.0 / float(self.sr), 2),
                    "header_crc_ok": True,
                    "loss_of_lock": False,
                    "field_samples_actual": int(sw_slot),
                    "sample_rate": int(self.sr),
                    "tx_lines_count": 0,
                    "interlace_step": 0,
                    "transport_mode": to_m,
                    "channels": 2,
                    "variable_fps": True,
                },
            )

        if self.mid == TRANSPORT_STEREO_SPLIT_YC:
            hdr_dec, hdr_ok = prep_pri["hdr_dec"], bool(prep_pri["hdr_ok"])
            vs_c_l = self._find_peer_vsync(self._ch_l, vs_c, fi)
            prep_sec = self._track_channel_prefix_and_header(
                self._ch_l, vs_c_l, has_header=False, max_len_samps=self._full_slot_samples, extra_hdr_bytes=2
            )
        elif self.mid == TRANSPORT_STEREO_PARALLEL_LR:
            vs_c_r = self._find_peer_vsync(self._ch_r, vs_c, fi)
            prep_sec = self._track_channel_prefix_and_header(
                self._ch_r, vs_c_r, has_header=True, max_len_samps=self._full_slot_samples, extra_hdr_bytes=2
            )
            if prep_pri is None and prep_sec is None:
                return self._emit_held_field(vs_c, fi, hdr_ok=False)
            ok_l = bool(prep_pri and prep_pri["hdr_ok"])
            ok_r = bool(prep_sec and prep_sec["hdr_ok"])
            hdr_ok = ok_l or ok_r
            hdr_dec = prep_pri["hdr_dec"] if ok_l else (prep_sec["hdr_dec"] if ok_r else None)
        else:
            hdr_dec, hdr_ok = prep_pri["hdr_dec"], bool(prep_pri["hdr_ok"])

        swap_refresh = self._force_scene_cut
        self._force_scene_cut = False

        self.crc_checks += 1
        if hdr_ok and hdr_dec is not None:
            self.crc_passes += 1
            self._last_bitmap = list(hdr_dec["bitmap"])
            cb_phase = int(hdr_dec["cb_phase"])
            scene_cut = bool(hdr_dec["scene_cut"]) or relock_cut
            frame_mode = int(hdr_dec["frame_mode"])
            weave_flag = int(hdr_dec.get("weave_flag", 0))
            scrub_slot = int(hdr_dec["scrub_slot"])
            interlace_step = int(hdr_dec.get("interlace_step", 2))
            band_tx_mask = int(hdr_dec.get("band_tx_mask", (1 << c.grid_rows) - 1))
            burst_fi = int(hdr_dec.get("burst_fi", 0))
            field_p_eff = burst_fi if interlace_step == 3 else fi
            if self.mid == TRANSPORT_MONO_BASE:
                interlace_step = int(c.interlace)
                band_tx_mask = (1 << c.grid_rows) - 1
                tx_rows = list(range(fi, c.height, c.interlace))
            else:
                tx_rows = compute_tx_row_list(c.height, c.grid_rows, field_p_eff, interlace_step, band_tx_mask)
        else:
            cb_phase = (f_seq // max(1, c.interlace)) & 1
            scene_cut = (f_seq == 0) or relock_cut
            frame_mode = 2 if not scene_cut else 0
            weave_flag = 0 if (scene_cut or self.weave_pattern == MOVIE_V2_WEAVE_PROGRESSIVE) else 1
            scrub_slot = compute_movie_v2_scrub_slot(f_seq, c.scrub_bands, c.interlace)
            interlace_step = int(c.interlace)
            band_tx_mask = (1 << c.grid_rows) - 1
            tx_rows = list(range(fi, c.height, c.interlace))

        n_tx = len(tx_rows)
        slot_len = stereo_slot_samples(self.mid, c, n_tx)
        self._expected_slot_samples = float(slot_len)
        self._last_hdr_ok = bool(hdr_ok)
        self._est_period = self._expected_slot_samples / max(0.75, min(1.30, self.speed_ratio))
        self._tx_rows_total += int(n_tx)
        self._last_weave_flag = weave_flag
        self.mode_counts[frame_mode] = self.mode_counts.get(frame_mode, 0) + 1

        mv_grid = np.asarray(self._last_bitmap, dtype=np.float64).reshape((c.grid_rows, c.grid_cols))
        mv_bool = mv_grid > 0.5
        if scene_cut:
            self._row_cb_mask.fill(0)
            self._row_has_data.fill(False)
            self._Y_base_tx.fill(0.0)
            self._Y_cb_hr.fill(0.0)
            self._cached_valid_row.fill(False)
            self._row_fresh_age.fill(99)
            self._chroma_valid[:, :] = False
            self._Cb_16.fill(0.5)
            self._Cr_16.fill(0.5)
        elif swap_refresh:
            mv_bool[:] = True
            band_tx_mask = (1 << c.grid_rows) - 1

        tile_h = c.height // c.grid_rows
        tile_warm_48 = np.zeros((c.grid_rows, c.grid_cols), dtype=bool)
        for ty in range(c.grid_rows):
            r0, r1 = ty * tile_h, (ty + 1) * tile_h
            for tx in range(c.grid_cols):
                tile_warm_48[ty, tx] = bool(
                    (not scene_cut)
                    and np.all(self._row_cb_mask[r0:r1, tx] == 3)
                    and np.all(self._row_has_data[r0:r1])
                )
        row_band_frozen_warm = np.zeros(c.height, dtype=bool)
        if self._early_exit and (not scene_cut) and (not swap_refresh):
            for ty in range(c.grid_rows):
                if (not np.any(mv_bool[ty, :])) and np.all(tile_warm_48[ty, :]):
                    row_band_frozen_warm[ty * tile_h : (ty + 1) * tile_h] = True

        prev_Y_base = self._Y_base_tx.copy()
        prev_Y_cb_avg = 0.5 * (self._Y_cb_hr[:, 0::2] + self._Y_cb_hr[:, 1::2])
        fresh_row = np.zeros(c.height, dtype=bool)
        self._cached_valid_row.fill(False)
        dropped_rows: List[int] = []
        fresh_y80_by_row: Dict[int, Tuple[int, Any]] = {}

        if self.mid == TRANSPORT_STEREO_PINGPONG:
            p_bb = self._get_perm(n_tx, self._cfg_bb.interleave_stride)
            nv = self._decode_channel_lines(
                prep_pri, tx_rows, p_bb, row_band_frozen_warm, mv_bool, cb_phase,
                "split8", fresh_row, dropped_rows, fresh_y80_by_row,
            )
            if nv <= 0:
                return self._emit_held_field(vs_c, fi, hdr_ok=hdr_ok)
        elif self.mid == TRANSPORT_STEREO_SPLIT_YC:
            if prep_sec is None:
                return self._emit_held_field(vs_c, fi, hdr_ok=hdr_ok)
            p_l = self._get_perm(n_tx, self._cfg_bb.interleave_stride)
            p_r = self._get_perm(n_tx, self._cfg_chr.interleave_stride)
            nv_l = self._decode_channel_lines(
                prep_sec, tx_rows, p_l, row_band_frozen_warm, mv_bool, cb_phase,
                "luma_only", fresh_row, dropped_rows, fresh_y80_by_row,
            )
            chr_dropped_rows: List[int] = []
            self._decode_channel_lines(
                prep_pri, tx_rows, p_r, row_band_frozen_warm, mv_bool, cb_phase,
                "chroma16", fresh_row, chr_dropped_rows, fresh_y80_by_row,
            )
            for dr_c in chr_dropped_rows:
                self._chroma_valid[dr_c, :] = False
            if nv_l <= 0:
                return self._emit_held_field(vs_c, fi, hdr_ok=hdr_ok)
        elif self.mid in (TRANSPORT_MONO_BASE, TRANSPORT_MONO_DIRTY_ROW, TRANSPORT_MONO_BURST_3_1):
            p_m = self._get_perm(n_tx, c.interleave_stride)
            nv = self._decode_channel_lines(
                prep_pri, tx_rows, p_m, row_band_frozen_warm, mv_bool, cb_phase,
                "split8", fresh_row, dropped_rows, fresh_y80_by_row,
            )
            if nv <= 0:
                return self._emit_held_field(vs_c, fi, hdr_ok=hdr_ok)
        else:
            ov_l = int(c.vs_samples + int(c.hdr_samples) + 16 * int(c.hdr_spb) + c.hs)
            ov_r = int(self._cfg_bb.vs_samples + int(self._cfg_bb.hdr_samples) + 16 * int(self._cfg_bb.hdr_spb) + self._cfg_bb.hs)
            rows_l, rows_r = split_parallel_rows(tx_rows, c.nom_line, self._cfg_bb.nom_line, ov_l, ov_r)
            nv_l = 0
            nv_r = 0
            y_l_rows: Dict[int, Tuple[int, Any]] = {}
            y_r_rows: Dict[int, Tuple[int, Any]] = {}
            if prep_pri is not None and rows_l:
                p_l = self._get_perm(len(rows_l), c.interleave_stride)
                nv_l = self._decode_channel_lines(
                    prep_pri, rows_l, p_l, row_band_frozen_warm, mv_bool, cb_phase,
                    "split8", fresh_row, dropped_rows, y_l_rows,
                )
            if prep_sec is not None and rows_r:
                p_r = self._get_perm(len(rows_r), self._cfg_bb.interleave_stride)
                nv_r = self._decode_channel_lines(
                    prep_sec, rows_r, p_r, row_band_frozen_warm, mv_bool, cb_phase,
                    "split8", fresh_row, dropped_rows, y_r_rows,
                )
            if y_l_rows and y_r_rows:
                lr_diffs: List[Any] = []
                lr_pairs: List[Tuple[Any, Any]] = []
                for rl_k, (_, yl_v) in y_l_rows.items():
                    for d_off in (-2, 2, -4, 4):
                        yr_hit = y_r_rows.get(rl_k + d_off)
                        if yr_hit is not None:
                            if abs(d_off) == 2:
                                lr_pairs.append((yl_v, yr_hit[1]))
                            d_lr = yl_v - yr_hit[1]
                            calm_lr = np.abs(d_lr) < 0.08
                            if np.any(calm_lr):
                                lr_diffs.append(d_lr[calm_lr])
                            break
                if lr_diffs:
                    flat_lr = np.concatenate(lr_diffs)
                    if len(flat_lr) >= 16:
                        lr_bias = float(np.clip(np.median(flat_lr), -0.04, 0.04))
                        for rl_k, (pl_b, yl_v) in y_l_rows.items():
                            y_l_rows[rl_k] = (pl_b, np.clip(yl_v - 0.5 * lr_bias, 0.0, 1.0))
                        for rr_k, (pr_b, yr_v) in y_r_rows.items():
                            y_r_rows[rr_k] = (pr_b, np.clip(yr_v + 0.5 * lr_bias, 0.0, 1.0))
                if len(lr_pairs) >= 6:
                    xp_lr = np.arange(c.tx_w, dtype=np.float64)
                    dxs_lr = np.linspace(-0.5, 0.5, 21)
                    errs_lr = np.zeros(len(dxs_lr), dtype=np.float64)
                    for yl_p, yr_p in lr_pairs:
                        yl_in = yl_p[4:-4]
                        for ki, dx_c in enumerate(dxs_lr):
                            errs_lr[ki] += float(np.mean((yl_in - np.interp(xp_lr[4:-4] + dx_c, xp_lr, yr_p)) ** 2))
                    dx_best = float(dxs_lr[int(np.argmin(errs_lr))])
                    if abs(dx_best) >= 0.08 and errs_lr[int(np.argmin(errs_lr))] < errs_lr[10]:
                        for rl_k, (pl_b, yl_v) in list(y_l_rows.items()):
                            y_l_rows[rl_k] = (pl_b, np.clip(np.interp(xp_lr - dx_best, xp_lr, yl_v), 0.0, 1.0))
            mtf_alpha = ch_l_fdm_mtf_alpha(self.profile)
            if y_l_rows and mtf_alpha > 0.0:
                # Match Ch L FDM horizontal MTF toward Ch R baseband without boosting flat noise
                for rl_k, (pl_b, yl_v) in list(y_l_rows.items()):
                    if len(yl_v) >= 6:
                        lap_l = 0.5 * (yl_v[:-2] + yl_v[2:]) - yl_v[1:-1]
                        yl_s = yl_v.copy()
                        yl_s[1:-1] = np.clip(
                            yl_v[1:-1] - mtf_alpha * np.where(np.abs(lap_l) > 0.012, lap_l, 0.0),
                            0.0,
                            1.0,
                        )
                        y_l_rows[rl_k] = (pl_b, yl_s)
            fresh_y80_by_row.update(y_l_rows)
            fresh_y80_by_row.update(y_r_rows)
            if (nv_l + nv_r) < max(3, int(0.25 * n_tx)):
                return self._emit_held_field(vs_c, fi, hdr_ok=hdr_ok)

        self._missed_fields = 0
        for r_abs, (_pb, y_val) in fresh_y80_by_row.items():
            self._Y_base_tx[r_abs] = y_val

        if hdr_ok and (not scene_cut) and interlace_step == 2:
            full_m = (1 << c.grid_rows) - 1
            if band_tx_mask != full_m:
                for r in range(c.height):
                    ty_r = int(self._r_grid_map[r])
                    if (not ((band_tx_mask >> ty_r) & 1)) and self._row_has_data[r] and (not fresh_row[r]) and (r not in dropped_rows):
                        has_phase = (self._row_cb_mask[r, self._c_grid_tx_map] & (1 << cb_phase)) != 0
                        if np.any(has_phase):
                            self._Y_base_tx[r] = np.where(has_phase, self._Y_cb_hr[r, cb_phase::2], self._Y_base_tx[r])
                            if np.all(has_phase):
                                self._cached_valid_row[r] = True

        if self._early_exit and not scene_cut:
            for r in range(c.height):
                if (not fresh_row[r]) and (not self._cached_valid_row[r]) and (r not in dropped_rows) and row_band_frozen_warm[r]:
                    has_phase = (self._row_cb_mask[r, self._c_grid_tx_map] & (1 << cb_phase)) != 0
                    if np.any(has_phase):
                        self._Y_base_tx[r] = np.where(has_phase, self._Y_cb_hr[r, cb_phase::2], self._Y_base_tx[r])
                        if np.all(has_phase):
                            self._cached_valid_row[r] = True

        self._row_fresh_age += 1
        for r in range(c.height):
            if fresh_row[r]:
                self._row_fresh_age[r] = 0
            elif r in dropped_rows:
                self._row_fresh_age[r] = 99
            elif self._cached_valid_row[r]:
                self._row_fresh_age[r] = min(int(self._row_fresh_age[r]), 1)

        mv_row_cols = mv_grid[self._r_grid_map[:, None], self._c_grid_tx_map[None, :]] > 0.5
        mv_row_hr = mv_grid[self._r_grid_map[:, None], self._c_grid_map[None, :]] > 0.5
        if scene_cut:
            self._cb_age[:] = 99
        for dr_r in dropped_rows:
            self._chroma_valid[dr_r, :] = False

        self._cb_age += 1
        for r in range(c.height):
            if fresh_row[r]:
                y_r = self._Y_base_tx[r]
                mv_c = mv_row_cols[r] | scene_cut
                if scene_cut:
                    self._row_cb_mask[r, :] = 3
                self._Y_cb_hr[r, 0::2] = np.where(mv_c | (cb_phase == 0), y_r, self._Y_cb_hr[r, 0::2])
                self._Y_cb_hr[r, 1::2] = np.where(mv_c | (cb_phase == 1), y_r, self._Y_cb_hr[r, 1::2])
                self._cb_age[r, 0::2] = np.where(mv_c | (cb_phase == 0), 0, self._cb_age[r, 0::2])
                self._cb_age[r, 1::2] = np.where(mv_c | (cb_phase == 1), 0, self._cb_age[r, 1::2])
            elif self._cached_valid_row[r]:
                has_p0 = (self._row_cb_mask[r, self._c_grid_tx_map] & 1) != 0
                has_p1 = (self._row_cb_mask[r, self._c_grid_tx_map] & 2) != 0
                self._cb_age[r, 0::2] = np.where(has_p0, np.minimum(self._cb_age[r, 0::2], 2), self._cb_age[r, 0::2])
                self._cb_age[r, 1::2] = np.where(has_p1, np.minimum(self._cb_age[r, 1::2], 2), self._cb_age[r, 1::2])

        valid_for_spat = fresh_row | self._cached_valid_row
        dropped_set = set(dropped_rows)
        for r in range(c.height):
            if valid_for_spat[r]:
                continue
            was_dropped = r in dropped_set
            pr = next((k for k in range(r - 1, -1, -1) if valid_for_spat[k]), None)
            nr = next((k for k in range(r + 1, c.height) if valid_for_spat[k]), None)
            if pr is not None and nr is not None:
                a = float(r - pr) / float(nr - pr)
                y_spat = (1.0 - a) * self._Y_base_tx[pr] + a * self._Y_base_tx[nr]
            elif pr is not None:
                y_spat = self._Y_base_tx[pr].copy()
            elif nr is not None:
                y_spat = self._Y_base_tx[nr].copy()
            else:
                y_spat = self._Y_base_tx[r].copy()

            if was_dropped:
                mv_eff_row = mv_row_cols[r].copy()
                use_cache = (
                    (~mv_eff_row)
                    & (self._cb_age[r, 0::2] <= 4)
                    & (self._cb_age[r, 1::2] <= 4)
                    & (not scene_cut)
                )
                y_cache_tx = np.where(use_cache, self._Y_cb_hr[r, cb_phase::2], 0.5 * (self._Y_cb_hr[r, 0::2] + self._Y_cb_hr[r, 1::2]))
                w_temp = use_cache.astype(np.float64)
                y_conc = w_temp * y_cache_tx + (1.0 - w_temp) * y_spat
                self._Y_base_tx[r] = y_conc
                self._Y_cb_hr[r, 0::2] = np.where(use_cache, self._Y_cb_hr[r, 0::2], y_spat)
                self._Y_cb_hr[r, 1::2] = np.where(use_cache, self._Y_cb_hr[r, 1::2], y_spat)
            else:
                if (not scene_cut) and (int(self._row_fresh_age[r]) <= 2) and (pr is not None) and (nr is not None):
                    nb_mot = 0.5 * (np.abs(self._Y_base_tx[pr] - prev_Y_base[pr]) + np.abs(self._Y_base_tx[nr] - prev_Y_base[nr]))
                    lo_env = np.minimum(self._Y_base_tx[pr], self._Y_base_tx[nr]) - 0.05
                    hi_env = np.maximum(self._Y_base_tx[pr], self._Y_base_tx[nr]) + 0.05
                    y_prev_safe = np.clip(prev_Y_base[r], lo_env, hi_env)
                    comb_ok = np.abs(prev_Y_base[r] - y_spat) < 0.14
                    w_wv = np.where(comb_ok, np.clip((0.045 - nb_mot) / 0.033, 0.0, 1.0), 0.0)
                    self._Y_base_tx[r] = w_wv * y_prev_safe + (1.0 - w_wv) * y_spat
                else:
                    self._Y_base_tx[r] = y_spat

        Y_base_hr = np.empty((c.height, c.disp_w), dtype=np.float64)
        Y_base_hr[:, :-1:2] = self._Y_base_tx
        tx = self._Y_base_tx
        mid_px = np.empty((c.height, c.tx_w - 1), dtype=np.float64)
        mid_px[:, 1:-1] = np.clip((-tx[:, :-3] + 9.0 * tx[:, 1:-2] + 9.0 * tx[:, 2:-1] - tx[:, 3:]) / 16.0, 0.0, 1.0)
        mid_px[:, 0] = 0.5 * (tx[:, 0] + tx[:, 1])
        mid_px[:, -1] = 0.5 * (tx[:, -2] + tx[:, -1])
        Y_base_hr[:, 1:-1:2] = mid_px
        Y_base_hr[:, -1] = tx[:, -1]

        use_weave = self._dec_decision.enable_refinement and (weave_flag == 1) and (self.weave_pattern != MOVIE_V2_WEAVE_PROGRESSIVE)
        if use_weave:
            warm_static = (~mv_row_hr) & (self._cb_age <= 3) & (not scene_cut)
            y_cb_clean = equalize_and_core_frozen_cb_hr(np, self._Y_cb_hr, Y_base_hr, warm_static, mv_bool, c.grid_rows, c.grid_cols)
            Y_disp = np.where(warm_static, y_cb_clean, Y_base_hr)
        else:
            Y_disp = Y_base_hr
        Y_disp = apply_vertical_scanline_coring(np, Y_disp, thr=0.026, thr_p4=0.022, h_coh=0.016)
        if self._dec_decision.enable_sharpening:
            Y_disp = restore_baseband_mtf_numpy(np, self._sp_ndimage, Y_disp, sigma=1.6, h_gain=1.2, v_gain=0.70, noise_thr=0.0005)

        cb_grid = self._Cb_16.copy()
        cr_grid = self._Cr_16.copy()
        for half_idx, (c_arr, v_col) in enumerate(((cb_grid, 0), (cb_grid, 1), (cr_grid, 2), (cr_grid, 3))):
            sl = slice(0, c.cw_half) if (half_idx % 2 == 0) else slice(c.cw_half, 2 * c.cw_half)
            v_rows = [r for r in range(c.height) if self._chroma_valid[r, v_col]]
            if not v_rows:
                continue
            if len(v_rows) >= 3:
                combed = c_arr[v_rows, sl].copy()
                for vi, r in enumerate(v_rows):
                    rp = v_rows[max(0, vi - 1)]
                    rn = v_rows[min(len(v_rows) - 1, vi + 1)]
                    combed[vi] = 0.25 * c_arr[rp, sl] + 0.50 * c_arr[r, sl] + 0.25 * c_arr[rn, sl]
                c_arr[v_rows, sl] = combed
            for r in range(c.height):
                if self._chroma_valid[r, v_col]:
                    continue
                pr = next((k for k in reversed(v_rows) if k < r), None)
                nr = next((k for k in v_rows if k > r), None)
                if pr is not None and nr is not None:
                    a = float(r - pr) / float(nr - pr)
                    c_arr[r, sl] = (1.0 - a) * c_arr[pr, sl] + a * c_arr[nr, sl]
                elif pr is not None:
                    c_arr[r, sl] = c_arr[pr, sl]
                elif nr is not None:
                    c_arr[r, sl] = c_arr[nr, sl]

        cb_grid = apply_vertical_scanline_coring(np, cb_grid, thr=0.022, thr_p4=0.022)
        cr_grid = apply_vertical_scanline_coring(np, cr_grid, thr=0.022, thr_p4=0.022)
        if self.mid != TRANSPORT_STEREO_SPLIT_YC:
            cb_grid = smooth_split8_center_seam(np, cb_grid, c.cw_half)
            cr_grid = smooth_split8_center_seam(np, cr_grid, c.cw_half)

        Cb_disp = np.empty((c.height, c.disp_w), dtype=np.float64)
        Cr_disp = np.empty((c.height, c.disp_w), dtype=np.float64)
        for r in range(c.height):
            Cb_disp[r] = np.interp(self._c_xi, self._c_xp, cb_grid[r]) - 0.5
            Cr_disp[r] = np.interp(self._c_xi, self._c_xp, cr_grid[r]) - 0.5
        Cb_disp, Cr_disp = apply_black_level_chroma_coring_numpy(Y_disp, Cb_disp, Cr_disp, np)

        R_f = np.clip(Y_disp + 1.402 * Cr_disp, 0.0, 1.0)
        G_f = np.clip(Y_disp - 0.344136 * Cb_disp - 0.714136 * Cr_disp, 0.0, 1.0)
        B_f = np.clip(Y_disp + 1.772 * Cb_disp, 0.0, 1.0)
        rgb_160 = np.clip(np.round(np.stack([R_f, G_f, B_f], axis=-1) * 255.0), 0.0, 255.0).astype(np.uint8)
        self._last_rgb_160 = rgb_160
        t_dec_end = time.perf_counter()
        dec_ms = (t_dec_end - t_f0) * 1000.0

        rgb_480, crt_stats = self.crt.process_frame(
            rgb_160,
            bitmap_48=self._last_bitmap,
            tile_warm_48=tile_warm_48,
            dropped_rows_120=dropped_rows,
            scene_cut=scene_cut,
            early_exit=self._early_exit,
            enable_chroma_coring=self._enable_chroma_coring,
            enable_sharpening=self._dec_decision.enable_sharpening,
        )
        self._last_rgb_480 = rgb_480
        t_crt_end = time.perf_counter()
        crt_ms = (t_crt_end - t_dec_end) * 1000.0 if self._enable_crt else 0.0
        tot_ms = (t_crt_end - t_f0) * 1000.0

        self.frames_decoded += 1
        self._mode_frame_counts[int(self.mid)] = self._mode_frame_counts.get(int(self.mid), 0) + 1
        if self.mid == TRANSPORT_STEREO_PINGPONG:
            self._pp_slot_idx += 1
        self.dropouts_concealed += len(dropped_rows)
        self._crt_tiles_total += int(crt_stats["crt_tiles_total"])
        self._crt_tiles_skipped += int(crt_stats["crt_tiles_skipped"])
        self._decode_ms_sum += dec_ms
        self._crt_ms_sum += crt_ms
        self._total_ms_sum += tot_ms

        s_slot_aud = (
            int(round(float(prep_pri["slot_start_exact"])))
            if (self.mid == TRANSPORT_STEREO_PINGPONG and prep_pri is not None and prep_pri.get("hdr_ok") and ("slot_start_exact" in prep_pri))
            else max(0, int(vs_c) - ch_pri.vs_len_s // 2)
        )
        if relock_cut:
            lead_off = 0.0 if self.mid == TRANSPORT_STEREO_PINGPONG else (0.02 * float(self.sr)) / self.speed_init
            self._aud_pos = float(s_slot_aud) + lead_off
            self._pp_prev_end = 0.0
            self._pp_prev_slope = 0.0
        pcm = self._slice_audio_pcm(
            slot_len,
            active_vid_ch=v_ch,
            slot_start_abs=(s_slot_aud if self.mid == TRANSPORT_STEREO_PINGPONG else None),
        )
        eff_fps = float(self.sr) / float(max(1, slot_len))
        rgb_out = rgb_480 if self._enable_crt else rgb_160
        out_h, out_w = rgb_out.shape[:2]

        meta = {
            "frame_idx": int(f_seq),
            "field_idx": int(fi),
            "profile_id": int(self.profile.profile_id),
            "weave_pattern": int(self.weave_pattern),
            "weave_flag": int(weave_flag),
            "frame_mode": int(frame_mode),
            "scene_cut": bool(scene_cut),
            "header_crc_ok": bool(hdr_ok),
            "loss_of_lock": False,
            "dropped_rows": tuple(sorted(dropped_rows)),
            "grid_cols": int(c.grid_cols),
            "grid_rows": int(c.grid_rows),
            "n_tiles": int(c.n_tiles),
            "bitmap": tuple(int(b) for b in self._last_bitmap),
            "decode_ms": round(dec_ms, 3),
            "crt_ms": round(crt_ms, 3),
            "total_ms": round(tot_ms, 3),
            "interlace_step": int(interlace_step),
            "band_tx_mask": int(band_tx_mask),
            "tx_lines_count": int(n_tx),
            "field_samples_actual": int(slot_len),
            "sample_rate": int(self.sr),
            "transport_mode": int(self.mid),
            "channels": 2,
            "variable_fps": True,
        }
        if self.throttle is not None:
            self._dec_decision = self.throttle.observe_frame(tot_ms)
        self._cur_c = int(vs_c)
        self._expected_fi = (fi + 1) % max(1, c.interlace)
        self._trim_rx(vs_c)

        return NBSCVideoFrame(
            rgb_bytes=rgb_out.tobytes(),
            width=int(out_w),
            height=int(out_h),
            frame_index=int(f_seq),
            field_index=int(fi),
            fps=float(eff_fps),
            speed_ratio=float(self.speed_ratio),
            dropouts_concealed=len(dropped_rows),
            decode_ms=round(dec_ms + crt_ms, 3),
            capture_ts=time.monotonic(),
            vitc_recovered=False,
            audio_pcm_48k=pcm,
            weave_pattern=int(self.weave_pattern),
            weave_flag=int(weave_flag),
            movie_v2_meta=meta,
        )

    def _primary_ch(self, slot_idx: int) -> _ChannelSignalState:
        if self.mid == TRANSPORT_STEREO_PINGPONG:
            return self._ch_l if ((slot_idx % 2) == 0) else self._ch_r
        if self.mid == TRANSPORT_STEREO_SPLIT_YC:
            return self._ch_r
        return self._ch_l

    def _process_ready_slots(self) -> List[NBSCVideoFrame]:
        np = self._np
        c = self.cfg
        out: List[NBSCVideoFrame] = []

        if not self._locked_initial:
            ch0 = self._primary_ch(0)
            rx_end = ch0.rx_origin + len(ch0.rx_buf)
            min_init = self._start_abs + int(0.65 * self._est_period) + self._need_payload
            if (not self._eof) and (rx_end < min_init):
                return out
            if rx_end - ch0.rx_origin < self._need_payload:
                return out
            w0 = max(ch0.rx_origin + ch0.vs_len_s // 2, self._start_abs - int(0.05 * self.sr))
            w1 = min(rx_end - self._need_payload, self._start_abs + int(0.65 * self._est_period))
            if w1 <= w0 + 4:
                return out
            met = ch0.local_vsync_metrics(w0, w1, (0,))
            if met is None:
                return out
            s0_loc, fmap = met
            sc0, env0 = fmap[0]
            c0_vs = s0_loc + int(np.argmax(sc0 * np.clip(env0 / 0.15, 0.0, 1.0)))
            self._locked_initial = True
            self._v0_abs = max(0, int(c0_vs) - ch0.vs_len_s // 2)
            lead_off = 0.0 if self.mid == TRANSPORT_STEREO_PINGPONG else (0.02 * float(self.sr)) / self.speed_init
            self._aud_pos = float(self._v0_abs) + lead_off
            self._cur_c = int(c0_vs)
            self._expected_fi = 0
            fr0 = self._decode_one_slot(c0_vs, 0, relock_cut=False)
            if fr0 is not None:
                out.append(fr0)

        while not self.signal_lost:
            ch_pri = self._primary_ch(self._pp_slot_idx)
            rx_end = (
                (self._ch_l.rx_origin + len(self._ch_l.rx_buf))
                if self.mid in (TRANSPORT_MONO_BASE, TRANSPORT_MONO_DIRTY_ROW, TRANSPORT_MONO_BURST_3_1)
                else min(
                    self._ch_l.rx_origin + len(self._ch_l.rx_buf),
                    self._ch_r.rx_origin + len(self._ch_r.rx_buf),
                )
            )
            spd_cur = max(0.75, min(1.30, float(self.speed_ratio)))
            cur_per = float(self._expected_slot_samples) / spd_cur
            max_per = float(self._full_slot_samples) / spd_cur
            min_per = float(self._min_slot_samples) / spd_cur

            if self._post_swap_relock:
                pred = float(self._post_swap_pred)
                need_end = int(round(pred + 1.18 * max_per))
                if (not self._eof) and (rx_end < need_end):
                    break
                if self._eof and (int(round(pred)) + self._need_payload > rx_end):
                    break
                w_half = max(320, int(0.16 * max(min_per, 2400.0)))
                lo = max(ch_pri.rx_origin + ch_pri.vs_len_s // 2, int(round(pred)) - w_half)
                hi = min(rx_end - ch_pri.vs_len_s // 2, int(round(pred)) + w_half)
                if hi <= lo + 4:
                    break
                f_cands = tuple(range(max(1, c.interlace)))
                met = ch_pri.local_vsync_metrics(lo, hi, f_cands)
                if met is None:
                    break
                s0_loc, fmap = met
                best_fi, best_i, best_val, best_sc = 0, int(round(pred)), -1.0, 0.0
                for cand_fi in f_cands:
                    sc_w, env_w = fmap[cand_fi]
                    obj_w = sc_w * np.clip(env_w / 0.15, 0.0, 1.0)
                    bi = int(np.argmax(obj_w))
                    if float(obj_w[bi]) > best_val:
                        best_val, best_fi, best_i, best_sc = float(obj_w[bi]), cand_fi, s0_loc + bi, float(sc_w[bi])
                if best_sc >= 0.35:
                    fi, vs_c = best_fi, best_i
                else:
                    fi, vs_c = 0, int(round(pred))
                self._post_swap_relock = False
                relock_cut = False
                if abs(float(vs_c) - pred) > 0.12 * max(min_per, 2400.0):
                    self._aud_pos = float(max(0, int(vs_c) - ch_pri.vs_len_s // 2))
            else:
                margin_ahead = (
                    int(round(1.65 * max_per + 0.90 * max_per))
                    if self._missed_fields >= 1
                    else int(round(cur_per + 1.18 * max_per))
                )
                if (not self._eof) and (rx_end < self._cur_c + margin_ahead):
                    break
                if self._eof and (self._cur_c + self._need_payload > rx_end):
                    break

                pred = float(self._cur_c) + cur_per
                relock_cut = False
                if self._missed_fields >= 1:
                    lo = max(ch_pri.rx_origin + ch_pri.vs_len_s // 2, self._cur_c + int(0.55 * min_per))
                    hi = min(rx_end - self._need_payload, self._cur_c + int(1.65 * max_per))
                    if hi <= lo + 4:
                        break
                    f_cands = tuple(range(max(1, c.interlace)))
                    met = ch_pri.local_vsync_metrics(lo, hi, f_cands)
                    if met is None:
                        break
                    s0_loc, fmap = met
                    best_fi, best_idx, best_val, best_sc, best_en = self._expected_fi, int(round(pred)), -1.0, 0.0, 0.0
                    for cand_fi in f_cands:
                        sc_w, env_w = fmap[cand_fi]
                        obj_w = sc_w * np.clip(env_w / 0.15, 0.0, 1.0)
                        bi = int(np.argmax(obj_w))
                        val = float(obj_w[bi])
                        if val > best_val:
                            best_val, best_fi, best_idx, best_sc, best_en = val, cand_fi, s0_loc + bi, float(sc_w[bi]), float(env_w[bi])
                    if best_sc >= 0.40 and best_en >= 0.08:
                        vs_c, fi, relock_cut = best_idx, best_fi, True
                    else:
                        vs_c, fi = int(round(pred)), self._expected_fi
                elif not self._last_hdr_ok:
                    lo = max(ch_pri.rx_origin + ch_pri.vs_len_s // 2, self._cur_c + int(0.82 * min_per))
                    hi = min(rx_end - ch_pri.vs_len_s // 2, self._cur_c + int(1.18 * max_per))
                    if hi <= lo + 4 or (self._eof and lo + self._need_payload > rx_end):
                        break
                    f_cands = tuple(range(max(1, c.interlace)))
                    met = ch_pri.local_vsync_metrics(lo, hi, f_cands)
                    if met is None:
                        break
                    s0_loc, fmap = met
                    best_fi, best_i, best_val, best_sc = self._expected_fi, int(round(pred)), -1.0, 0.0
                    for cand_fi in f_cands:
                        sc_w, env_w = fmap[cand_fi]
                        obj_w = sc_w * np.clip(env_w / 0.15, 0.0, 1.0)
                        bi = int(np.argmax(obj_w))
                        if float(obj_w[bi]) > best_val:
                            best_val, best_fi, best_i, best_sc = float(obj_w[bi]), cand_fi, s0_loc + bi, float(sc_w[bi])
                    if best_sc >= 0.35:
                        fi, vs_c = best_fi, best_i
                        if best_fi != self._expected_fi or abs(float(vs_c) - pred) > 0.05 * max_per:
                            relock_cut = True
                    else:
                        fi, vs_c = self._expected_fi, int(round(pred))
                else:
                    lo = max(self._cur_c + int(0.85 * cur_per), int(pred - 0.08 * cur_per))
                    hi = min(rx_end - ch_pri.vs_len_s // 2, int(pred + 0.08 * cur_per))
                    if hi <= lo + 4 or (self._eof and int(pred) + self._need_payload > rx_end):
                        break
                    fi = self._expected_fi
                    f_cands_l = (fi,) if fi == 0 else (fi, 0)
                    met = ch_pri.local_vsync_metrics(lo, hi, f_cands_l)
                    if met is None:
                        break
                    s0_loc, fmap = met
                    sc_w, env_w = fmap[fi]
                    obj_w = sc_w * np.clip(env_w / 0.15, 0.0, 1.0)
                    bi_e = int(np.argmax(obj_w))
                    best_i = s0_loc + bi_e
                    best_val_e = float(obj_w[bi_e])
                    best_sc_e = float(sc_w[bi_e])
                    if fi != 0 and 0 in fmap:
                        sc_0, env_0 = fmap[0]
                        obj_0 = sc_0 * np.clip(env_0 / 0.15, 0.0, 1.0)
                        bi_0 = int(np.argmax(obj_0))
                        if float(sc_0[bi_0]) >= 0.45 and float(obj_0[bi_0]) > 1.15 * best_val_e:
                            best_i = s0_loc + bi_0
                            best_sc_e = float(sc_0[bi_0])
                    if best_sc_e >= 0.35:
                        step = float(best_i - self._cur_c)
                        meas_spd = self._expected_slot_samples / max(1.0, step)
                        if 0.85 * self.speed_init <= meas_spd <= 1.15 * self.speed_init:
                            self.speed_ratio = max(0.75, min(1.30, 0.78 * self.speed_ratio + 0.22 * meas_spd))
                            self._est_period = self._expected_slot_samples / self.speed_ratio
                        vs_c = best_i
                    else:
                        vs_c = int(round(pred))

            if vs_c + self._need_payload > rx_end:
                break
            if self._eof:
                chk_s = max(0, vs_c - ch_pri.rx_origin + int(0.15 * min_per))
                chk_e = min(len(ch_pri.rx_buf), vs_c - ch_pri.rx_origin + int(0.85 * min_per))
                if chk_e > chk_s + 32:
                    if float(np.sqrt(np.mean(ch_pri.rx_buf[chk_s:chk_e] ** 2))) < 0.16:
                        break
            fr = self._decode_one_slot(vs_c, fi, relock_cut=relock_cut)
            if fr is None:
                break
            out.append(fr)
        return out

    def _cancel_pilot_xtalk(self, fdm_sig: Any, bb_sig: Any) -> Tuple[Any, Any]:
        np = self._np
        n_b = len(fdm_sig)
        f_p = float(self.cfg.pilot_hz) * self.speed_init
        t_p = (self._xtalk_sample_pos + np.arange(n_b, dtype=np.float64)) / float(self.sr)
        self._xtalk_sample_pos += n_b
        if n_b >= 64:
            hw = self._xtalk_hann_cache.get(n_b)
            if hw is None:
                w = np.hanning(n_b)
                hw = (w, max(1.0, float(np.sum(w))))
                self._xtalk_hann_cache[n_b] = hw
            w, w_sum = hw
            exp_p = np.exp(-1j * 2.0 * math.pi * f_p * t_p) * w
            p_fdm = np.sum(fdm_sig * exp_p) / w_sum
            if abs(p_fdm) > 0.02:
                p_bb = np.sum(bb_sig * exp_p) / w_sum
                c_rat = (p_bb * np.conj(p_fdm)) / float(abs(p_fdm) ** 2)
                c_mag = abs(c_rat)
                if c_mag > 0.25:
                    c_rat = c_rat * (0.25 / c_mag)
                self._xtalk_n += 1
                eta = 0.08 if self._xtalk_n > 8 else (1.0 / float(self._xtalk_n))
                self._xtalk_z = (1.0 - eta) * self._xtalk_z + eta * c_rat
                self._xtalk_p = (1.0 - eta) * self._xtalk_p + eta * float(abs(c_rat) ** 2)
                coh = abs(self._xtalk_z) / math.sqrt(max(1e-12, self._xtalk_p))
                re_z = float(np.real(self._xtalk_z))
                im_z = abs(float(np.imag(self._xtalk_z)))
                if self._xtalk_n >= 6 and coh >= 0.38 and 0.012 <= re_z <= 0.12 and im_z <= 0.40 * re_z:
                    self._xtalk_alpha = re_z
                else:
                    self._xtalk_alpha = 0.80 * self._xtalk_alpha if self._xtalk_alpha >= 0.008 else 0.0
        a_xt = self._xtalk_alpha
        if a_xt >= 0.012:
            inv_d = 1.0 / (1.0 - a_xt * a_xt)
            return inv_d * (fdm_sig - a_xt * bb_sig), inv_d * (bb_sig - a_xt * fdm_sig)
        return fdm_sig, bb_sig

    def _push_active_demod(self, al: Any, ar: Any) -> None:
        np = self._np
        if self.mid == TRANSPORT_STEREO_PINGPONG:
            self._ch_l.push_samples(al)
            self._ch_r.push_samples(ar)
        elif self.mid == TRANSPORT_STEREO_SPLIT_YC:
            ar_c, al_c = self._cancel_pilot_xtalk(ar, al)
            self._ch_l.push_samples(al_c)
            v_r, a_r = self._fdm_demod.process_np(ar_c)  # type: ignore[union-attr]
            self._ch_r.push_samples(v_r)
            if len(a_r) > 0:
                a_arr = np.asarray(a_r, dtype=np.float64)
                self._aud_buf = np.concatenate([self._aud_buf, a_arr]) if len(self._aud_buf) > 0 else a_arr.copy()
        elif self.mid in (TRANSPORT_MONO_BASE, TRANSPORT_MONO_DIRTY_ROW, TRANSPORT_MONO_BURST_3_1):
            v_l, a_l = self._fdm_demod.process_np(al)  # type: ignore[union-attr]
            self._ch_l.push_samples(v_l)
            if len(a_l) > 0:
                a_arr = np.asarray(a_l, dtype=np.float64)
                self._aud_buf = np.concatenate([self._aud_buf, a_arr]) if len(self._aud_buf) > 0 else a_arr.copy()
        else:
            al_c, ar_c = self._cancel_pilot_xtalk(al, ar)
            v_l, a_l = self._fdm_demod.process_np(al_c)  # type: ignore[union-attr]
            self._ch_l.push_samples(v_l)
            self._ch_r.push_samples(ar_c)
            if len(a_l) > 0:
                a_arr = np.asarray(a_l, dtype=np.float64)
                self._aud_buf = np.concatenate([self._aud_buf, a_arr]) if len(self._aud_buf) > 0 else a_arr.copy()

    def _flush_active_demod(self) -> None:
        np = self._np
        if self.mid == TRANSPORT_STEREO_PINGPONG:
            pass
        else:
            v_tail, a_tail = self._fdm_demod.flush_np()  # type: ignore[union-attr]
            if len(a_tail) > 0:
                a_arr = np.asarray(a_tail, dtype=np.float64)
                self._aud_buf = np.concatenate([self._aud_buf, a_arr]) if len(self._aud_buf) > 0 else a_arr.copy()
            if self.mid == TRANSPORT_STEREO_SPLIT_YC:
                self._ch_r.push_samples(v_tail)
            else:
                self._ch_l.push_samples(v_tail)
        self._ch_l.flush()
        self._ch_r.flush()

    def feed_stereo(self, ch_l: Sequence[float], ch_r: Sequence[float]) -> List[NBSCVideoFrame]:
        np = self._np
        if ch_l is None or len(ch_l) == 0:
            return []
        al = np.asarray(ch_l, dtype=np.float64)
        ar = np.asarray(ch_r if (ch_r is not None and len(ch_r) > 0) else ch_l, dtype=np.float64)
        n_c = min(len(al), len(ar))
        al = al[:n_c]
        ar = ar[:n_c]
        self._raw_l = np.concatenate([self._raw_l, al]) if len(self._raw_l) > 0 else al.copy()
        self._raw_r = np.concatenate([self._raw_r, ar]) if len(self._raw_r) > 0 else ar.copy()
        self._push_active_demod(al, ar)
        return self._process_ready_slots()

    def feed(self, mono_samples: Sequence[float]) -> List[NBSCVideoFrame]:
        return self.feed_stereo(mono_samples, mono_samples)

    def mark_eof(self) -> List[NBSCVideoFrame]:
        self._eof = True
        self._flush_active_demod()
        return self._process_ready_slots()

    def get_stats(self) -> Dict[str, Any]:
        n_f = max(1, self.frames_decoded)
        crc_pct = 100.0 * float(self.crc_passes) / float(max(1, self.crc_checks))
        return {
            "movie_mode_v2": True,
            "profile_name": self.profile.name,
            "profile_id": int(self.profile.profile_id),
            "sample_rate": int(self.sr),
            "weave_pattern": int(self.weave_pattern),
            "transport_mode": int(self.mid),
            "transport_name": self.transport_spec.name,
            "mode_swaps": list(self._mode_swaps),
            "mode_frame_counts": dict(self._mode_frame_counts),
            "channels": 2,
            "variable_fps": True,
            "tx_rows_total": int(self._tx_rows_total),
            "mean_tx_lines_per_field": round(float(self._tx_rows_total) / float(n_f), 2),
            "frames_decoded": int(self.frames_decoded),
            "dropouts_concealed": int(self.dropouts_concealed),
            "loss_of_lock_fields": int(self.loss_of_lock_fields),
            "header_crc_checks": int(self.crc_checks),
            "header_crc_passes": int(self.crc_passes),
            "header_crc_pass_pct": round(crc_pct, 2),
            "movie_preframe_crc_pass_pct": round(crc_pct, 1),
            "movie_mode_counts": dict(self.mode_counts),
            "mean_decode_ms": round(self._decode_ms_sum / float(n_f), 3),
            "mean_crt_ms": round(self._crt_ms_sum / float(n_f), 3),
            "mean_total_ms": round(self._total_ms_sum / float(n_f), 3),
            "scanline_skip_pct": round(100.0 * float(self._scanlines_skipped) / float(max(1, self._scanlines_total)), 2),
            "crt_tile_skip_pct": round(100.0 * float(self._crt_tiles_skipped) / float(max(1, self._crt_tiles_total)), 2),
        }
