"""
video_crush.py - 10-Stage Incremental Video Downscaler for Cassette Tapes
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Architectural Intent:
    Adapts modern video files (`.mp4`, `.mkv`, `.avi`, `.mov`, `.webm`, `.gif`)
    to fit within physical cassette tape audio duration limits (20–25 minute
    safe target, 25–30 minute extended bypass) while preserving maximum visual
    resolution and motion fluidity.

    10-Stage Fine-Grained Incremental Design:
    Instead of coarse fixed jumps, `VideoCrusher` applies fine-grained per-turn
    increments (`-50 px` horizontal resolution per turn, `-5 FPS` frame rate per
    turn, or both `-50 px` and `-5 FPS` per turn) organized across 10 progressive
    stages. This allows shorter or moderately over-limit videos to succeed after
    only a few gentle increments at much higher resolution and frame rate, while
    deleting intermediate loop files whenever a stage family fails to fit:

    - Stage 1  (High-Tier Resolution Increments: -50px/turn, Original FPS, CRF 28)
    - Stage 2  (Mid-Tier Resolution Increments: -50px/turn, Original FPS, CRF 32)
    - Stage 3  (Shape-Floor Resolution Increments: -50px/turn to 128p, Original FPS, CRF 35)
    - Stage 4  (High/Mid Frame Rate Increments: -5 FPS/turn, High Width, CRF 32)
    - Stage 5  (Deep Frame Rate Increments: -5 FPS/turn to 10-5 FPS Floor, Mid Width, CRF 35)
    - Stage 6  (Combined Dual Increments — High/Mid Tier: -50px & -5 FPS/turn, CRF 35)
    - Stage 7  (Combined Dual Increments — Compact Tier: -50px & -5 FPS/turn to 128p @ 5fps, CRF 38)
    - Stage 8  (Combined Dual Increments — Deep Color Compression: -50px & -5 FPS/turn, CRF 42)
    - Stage 9  (Monochrome B&W Increments — Standard Tier: -50px & -5 FPS/turn, hue=s=0, CRF 38)
    - Stage 10 (Monochrome B&W Increments — Ultra-Crushed Floor: -50px & -5 FPS/turn to 96p @ 5fps, CRF 44)

    Increment Counter & Increment Limiter:
    - Tracks an internal and visible increment counter (`VideoCrusher.last_increment_count`)
      across all turns and emits live updates via `increment_callback`.
    - Honors the `increment_limit` setting (`0` = Infinite, `1–100` = maximum increments).
    - If `increment_limit` is reached:
        * Inform the user immediately.
        * If the latest incremented file is within tape breach limits (`<= 30 mins`),
          automatically save it as `<name>_crushed.mp4`.
        * If it still exceeds the 30-minute breach limit, ask the user whether to
          delete the temporary loop file(s) or save the current incremented file anyway.

    Storage & File Safety Invariants:
    1. Rolling Loop Buffer: At most `MAX_LOOP_FILES = 5` temporary `_loop_N.mp4`
       files exist on disk at any moment; older loop files are pruned automatically.
    2. Original File Preservation: The user's source video is never modified or
       deleted under any circumstance.
    3. Playable Output: The winning loop file is renamed to `<name>_crushed.mp4`
       (standard H.264 `yuv420p` with `+faststart`) so it can be viewed immediately
       before encoding to tape and after decoding back from tape.
"""

import os
import sys
sys.dont_write_bytecode = True

import json
import shutil
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

SAFE_LIMIT_SEC = 25 * 60    # 1500 seconds (25 minutes target limit)
BYPASS_LIMIT_SEC = 30 * 60  # 1800 seconds (30 minutes hard bypass limit)
MAX_LOOP_FILES = 5          # Maximum concurrent temporary loop files retained

RES_INCREMENT_PX = 50       # Resolution reduction per increment turn (-50 px width)
FPS_INCREMENT_STEP = 5.0    # Frame rate reduction per increment turn (-5 FPS)
TOTAL_STAGES = 10           # Total progressive stages in the VideoCrusher pipeline

from Reely_Core.core.paths import GUI_SETTINGS_FILE as SETTINGS_PATH

# Terminal ANSI styling
BOLD = "\033[1m"
CYAN = "\033[96m"
YELLOW = "\033[93m"
GREEN = "\033[92m"
RED = "\033[91m"
MAGENTA = "\033[95m"
RESET = "\033[0m"
DIM = "\033[2m"


class VideoCrusher:
    """
    Orchestrates video inspection, 10-stage FFmpeg incremental transcoding
    (`-50px` width / `-5 FPS` per turn), internal and visible increment counting,
    increment limiter enforcement, rolling 5-file loop buffer management, and
    interactive previewing.
    """

    # Internal state tracking for the most recent workflow execution
    last_increment_count: int = 0
    last_increment_limit: int = 0
    last_stage_reached: int = 0

    @staticmethod
    def is_video_file(file_path: str) -> bool:
        """Returns True if `file_path` has a supported video or animation extension."""
        video_exts = (".mp4", ".mkv", ".avi", ".mov", ".webm", ".flv", ".wmv", ".m4v", ".gif")
        return file_path.lower().endswith(video_exts)

    @staticmethod
    def load_increment_limit_from_settings() -> int:
        """
        Reads `increment_limit` from `logs/gui_settings.json` (`0` = Infinite,
        `1..100` = max allowed increments). Defaults to `0` if not configured.
        """
        if os.path.isfile(SETTINGS_PATH):
            try:
                with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and "increment_limit" in data:
                    val = int(data["increment_limit"])
                    return max(0, min(100, val))
            except Exception:
                pass
        return 0

    @staticmethod
    def estimate_tape_seconds(file_size_bytes: int, baud: int = 1200) -> float:
        """
        Estimates the total cassette audio duration (in seconds) required to
        modulate a file of `file_size_bytes` at `baud` bits per second.

        Matches `CassetteApp.estimate_track_seconds` (31-byte archive header,
        11 UART bits per byte, plus 9.0 seconds for spoken cue, pilot, and trailer).
        """
        payload_bytes = 31 + file_size_bytes
        data_seconds = (payload_bytes * 11) / baud
        voice_and_pilot_seconds = 9.0
        return data_seconds + voice_and_pilot_seconds

    @staticmethod
    def probe_video(file_path: str) -> Dict[str, Any]:
        """
        Inspects a video's width, height, and frame rate using `ffprobe`.

        Returns:
            Dictionary with `'width'` (int), `'height'` (int), and `'fps'` (float).
        """
        info: Dict[str, Any] = {"width": 640, "height": 480, "fps": 24.0}
        ffprobe = shutil.which("ffprobe")
        if not ffprobe:
            return info

        cmd = [
            ffprobe, "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height,r_frame_rate",
            "-of", "json",
            file_path
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            if res.returncode == 0:
                data = json.loads(res.stdout)
                streams = data.get("streams", [])
                if streams:
                    st = streams[0]
                    info["width"] = int(st.get("width", 640))
                    info["height"] = int(st.get("height", 480))
                    fps_str = st.get("r_frame_rate", "24/1")
                    if "/" in fps_str:
                        num, den = fps_str.split("/", 1)
                        if float(den) > 0:
                            info["fps"] = round(float(num) / float(den), 2)
                    else:
                        info["fps"] = float(fps_str)
        except Exception:
            pass
        return info

    @staticmethod
    def _split_into_chunks(items: List[Any], num_chunks: int) -> List[List[Any]]:
        """Splits `items` into `num_chunks` non-empty sequential sublists where possible."""
        if not items:
            return [[] for _ in range(num_chunks)]
        n = len(items)
        chunks: List[List[Any]] = []
        for i in range(num_chunks):
            start = (i * n) // num_chunks
            end = ((i + 1) * n) // num_chunks
            chunks.append(items[start:end])
        # Ensure every chunk has at least 1 item by borrowing from adjacent chunks if needed
        for i in range(num_chunks):
            if not chunks[i]:
                donor = items[min(i, len(items) - 1)]
                chunks[i] = [donor]
        return chunks

    @classmethod
    def build_10_stage_schedule(
        cls,
        orig_w: int,
        orig_fps: float,
    ) -> List[Tuple[int, str, str, List[Tuple[int, float, int, bool, str]]]]:
        """
        Builds the 10-Stage Incremental Downscaling Schedule for a source video
        of width `orig_w` and frame rate `orig_fps`.

        Every turn reduces:
          - Resolution by `RES_INCREMENT_PX` (50 px) in Stages 1–3,
          - Frame rate by `FPS_INCREMENT_STEP` (5 FPS) in Stages 4–5,
          - Both Resolution (-50 px) AND Frame Rate (-5 FPS) in Stages 6–8,
          - Monochrome B&W with combined (-50 px & -5 FPS) increments in Stages 9–10.

        Returns:
            List of 10 tuples: `(stage_num, family_key, stage_title, steps_list)`
            where each step in `steps_list` is `(width, fps, crf, is_mono, description)`.
        """
        safe_w = max(128, int(orig_w))
        safe_fps = max(5.0, min(240.0, float(orig_fps)))

        # ------------------------------------------------------------------
        # 1. Resolution-Only Increments (-50px per turn, keeping orig_fps)
        # ------------------------------------------------------------------
        res_widths: List[int] = []
        curr_w = safe_w - RES_INCREMENT_PX
        while curr_w > 128:
            res_widths.append(curr_w)
            curr_w -= RES_INCREMENT_PX
        res_widths.append(128)

        res_chunks = cls._split_into_chunks(res_widths, 3)
        stage1_steps = [
            (w, safe_fps, 28, False, f"Res -50px Increment -> {w}p width @ {safe_fps:g} FPS (CRF 28)")
            for w in res_chunks[0]
        ]
        stage2_steps = [
            (w, safe_fps, 32, False, f"Res -50px Increment -> {w}p width @ {safe_fps:g} FPS (CRF 32)")
            for w in res_chunks[1]
        ]
        stage3_steps = [
            (w, safe_fps, 35, False, f"Res -50px Floor Increment -> {w}p width @ {safe_fps:g} FPS (CRF 35)")
            for w in res_chunks[2]
        ]

        # ------------------------------------------------------------------
        # 2. Frame-Rate-Only Increments (-5 FPS per turn down to 5 FPS floor)
        # ------------------------------------------------------------------
        fps_vals: List[float] = []
        curr_f = round(safe_fps - FPS_INCREMENT_STEP, 2)
        while curr_f > 5.0:
            fps_vals.append(curr_f)
            curr_f = round(curr_f - FPS_INCREMENT_STEP, 2)
        fps_vals.append(5.0)

        fps_chunks = cls._split_into_chunks(fps_vals, 2)
        s4_w = min(safe_w, 640)
        s5_w = min(safe_w, 360)
        stage4_steps = [
            (s4_w, f, 32, False, f"FPS -5 Increment -> {f:g} FPS @ {s4_w}p width (CRF 32)")
            for f in fps_chunks[0]
        ]
        stage5_steps = [
            (s5_w, f, 35, False, f"FPS -5 Floor Increment -> {f:g} FPS @ {s5_w}p width (CRF 35)")
            for f in fps_chunks[1]
        ]

        # ------------------------------------------------------------------
        # 3. Combined Increments (-50px Width AND -5 FPS per turn)
        # ------------------------------------------------------------------
        comb_pairs: List[Tuple[int, float]] = []
        cw = safe_w - RES_INCREMENT_PX
        cf = round(safe_fps - FPS_INCREMENT_STEP, 2)
        while cw > 112 or cf > 5.0:
            clamped_w = max(112, cw)
            clamped_f = max(5.0, cf)
            if not comb_pairs or comb_pairs[-1] != (clamped_w, clamped_f):
                comb_pairs.append((clamped_w, clamped_f))
            if cw <= 112 and cf <= 5.0:
                break
            cw -= RES_INCREMENT_PX
            cf = round(cf - FPS_INCREMENT_STEP, 2)
        if not comb_pairs or comb_pairs[-1] != (112, 5.0):
            comb_pairs.append((112, 5.0))

        comb_chunks = cls._split_into_chunks(comb_pairs, 3)
        stage6_steps = [
            (w, f, 35, False, f"Combined (-50px & -5 FPS) -> {w}p @ {f:g} FPS (CRF 35)")
            for w, f in comb_chunks[0]
        ]
        stage7_steps = [
            (w, f, 38, False, f"Combined (-50px & -5 FPS) -> {w}p @ {f:g} FPS (CRF 38)")
            for w, f in comb_chunks[1]
        ]
        stage8_steps = [
            (w, f, 42, False, f"Deep Combined (-50px & -5 FPS) -> {w}p @ {f:g} FPS (CRF 42)")
            for w, f in comb_chunks[2]
        ]

        # ------------------------------------------------------------------
        # 4. Monochrome (B&W) Increments (-50px Width AND -5 FPS per turn)
        # ------------------------------------------------------------------
        mono_pairs: List[Tuple[int, float]] = []
        mw = min(safe_w, 420)
        mf = min(safe_fps, 25.0)
        while mw > 96 or mf > 5.0:
            clamped_mw = max(96, mw)
            clamped_mf = max(5.0, mf)
            if not mono_pairs or mono_pairs[-1] != (clamped_mw, clamped_mf):
                mono_pairs.append((clamped_mw, clamped_mf))
            if mw <= 96 and mf <= 5.0:
                break
            mw -= RES_INCREMENT_PX
            mf = round(mf - FPS_INCREMENT_STEP, 2)
        if not mono_pairs or mono_pairs[-1] != (96, 5.0):
            mono_pairs.append((96, 5.0))

        mono_chunks = cls._split_into_chunks(mono_pairs, 2)
        stage9_steps = [
            (w, f, 38, True, f"Monochrome B&W (-50px & -5 FPS) -> {w}p @ {f:g} FPS (CRF 38)")
            for w, f in mono_chunks[0]
        ]
        stage10_steps = [
            (w, f, 44, True, f"Monochrome Ultra-Floor (-50px & -5 FPS) -> {w}p @ {f:g} FPS (CRF 44)")
            for w, f in mono_chunks[1]
        ]

        return [
            (1, "res", "STAGE 1/10: High-Tier Resolution Increments (-50px/turn, High FPS, CRF 28)", stage1_steps),
            (2, "res", "STAGE 2/10: Mid-Tier Resolution Increments (-50px/turn, High FPS, CRF 32)", stage2_steps),
            (3, "res", "STAGE 3/10: Shape-Floor Resolution Increments (-50px/turn to 128p, CRF 35)", stage3_steps),
            (4, "fps", "STAGE 4/10: High/Mid Frame Rate Increments (-5 FPS/turn, CRF 32)", stage4_steps),
            (5, "fps", "STAGE 5/10: Deep Frame Rate Increments (-5 FPS/turn to 10-5 FPS Floor, CRF 35)", stage5_steps),
            (6, "both", "STAGE 6/10: Combined Dual Increments — High/Mid Tier (-50px & -5 FPS/turn, CRF 35)", stage6_steps),
            (7, "both", "STAGE 7/10: Combined Dual Increments — Compact Tier (-50px & -5 FPS/turn, CRF 38)", stage7_steps),
            (8, "both", "STAGE 8/10: Combined Dual Increments — Deep Color Compression (CRF 42)", stage8_steps),
            (9, "mono", "STAGE 9/10: Monochrome (Black & White) Increments (-50px & -5 FPS/turn, CRF 38)", stage9_steps),
            (10, "mono", "STAGE 10/10: Monochrome (Black & White) Ultra-Floor Increments (to 96p @ 5 FPS, CRF 44)", stage10_steps),
        ]

    @staticmethod
    def encode_pass(
        input_file: str,
        output_file: str,
        width: int,
        fps: float,
        crf: int,
        strip_audio: bool = True,
        monochrome: bool = False
    ) -> bool:
        """
        Executes a single FFmpeg H.264 (`libx264`) transcoding pass that outputs
        an immediately playable `.mp4` container (`yuv420p`, `+faststart`).

        Uses Lanczos scaling with even-dimension truncation (`trunc(.../2)*2`) so
        arbitrary or odd-width input videos never fail `yuv420p` chroma subsampling.
        """
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise RuntimeError("ffmpeg not found on system.")

        # Ensure width and height are strictly divisible by 2 for yuv420p H.264
        filters = [f"scale='trunc(min({width},iw)/2)*2':-2:flags=lanczos", f"fps={fps}"]
        if monochrome:
            # Zero out color saturation so chroma planes compress to near-zero bits
            filters.append("hue=s=0")

        vf_filter = ",".join(filters)

        cmd = [
            ffmpeg, "-y",
            "-threads", "0",
            "-i", input_file,
            "-vf", vf_filter,
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", str(crf),
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart"
        ]

        if strip_audio:
            cmd.append("-an")
        else:
            cmd.extend(["-c:a", "aac", "-b:a", "24k", "-ac", "1", "-ar", "22050"])

        cmd.append(output_file)

        try:
            res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)
            return res.returncode == 0 and os.path.isfile(output_file) and os.path.getsize(output_file) > 0
        except subprocess.TimeoutExpired:
            return False

    @staticmethod
    def cleanup_files(file_list: List[str], keep_file: Optional[str] = None) -> None:
        """Deletes temporary loop files in `file_list` while preserving `keep_file`."""
        for p in list(file_list):
            if p != keep_file and os.path.isfile(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        file_list.clear()

    @staticmethod
    def preview_video(video_path: str) -> bool:
        """Launches `ffplay` or the OS native file viewer (`os.startfile`, `open`, or `xdg-open`)."""
        if not video_path or not os.path.isfile(video_path):
            return False
        ffplay = shutil.which("ffplay")
        print(f"{CYAN}Opening video preview for '{os.path.basename(video_path)}' (close player window when done)...{RESET}")
        try:
            if ffplay:
                subprocess.run(
                    [ffplay, "-autoexit", "-window_title", f"Cassette Preview: {os.path.basename(video_path)}", video_path],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return True
            if sys.platform == "win32":
                startfile = getattr(os, "startfile", None)
                if callable(startfile):
                    startfile(os.path.abspath(video_path))
                    return True
                import webbrowser
                from pathlib import Path

                webbrowser.open(Path(video_path).resolve().as_uri())
                return True
            if sys.platform == "darwin":
                open_bin = shutil.which("open") or "open"
                subprocess.Popen([open_bin, video_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return True
            xdg_open = shutil.which("xdg-open")
            if xdg_open:
                subprocess.Popen([xdg_open, video_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return True
            return False
        except Exception as e:
            print(f"{YELLOW}Could not open preview player: {e}{RESET}")
            return False

    last_nbsc_wav_path: Optional[str] = None

    @classmethod
    def process_video_workflow(
        cls,
        video_path: str,
        output_dir: str,
        baud: int = 1200,
        interactive: bool = True,
        increment_limit: Optional[int] = None,
        force_monochrome: bool = False,
        increment_callback: Optional[Callable[[int, int, str], None]] = None,
        auto_nbsc: bool = False,
        nbsc_preset: str = "r10_standard",
        nbsc_color: bool = True,
        nbsc_encoding_mode: str = "hifi",
        nbsc_tape_type: Optional[str] = None,
        nbsc_audio_mode: str = "vbi_video_first",
        nbsc_hs_samples: Optional[int] = None,
        nbsc_porch_samples: Optional[int] = None,
        nbsc_vbi_audio_key: str = "none",
        nbsc_audio_cap_db: float = -10.0,
        nbsc_override_limits: bool = False,
        nbsc_auto_crop: bool = False,
        nbsc_auto_rotate_vertical: bool = True,
        nbsc_max_duration_sec: Optional[float] = None,
        nbsc_width: Optional[int] = None,
        nbsc_height: Optional[int] = None,
        nbsc_fps: Optional[float] = None,
        nbsc_channels: Optional[int] = None,
        nbsc_bw_low_hz: Optional[float] = None,
        nbsc_bw_high_hz: Optional[float] = None,
        nbsc_movie_mode: bool = False,
        nbsc_movie_detail_ch2: bool = False,
        nbsc_movie_res_mode: str = "auto",
        nbsc_movie_audio_mode: str = "fdm_4k_guarded",
        nbsc_movie_mode_v2: bool = False,
        nbsc_movie_v2_transport: str = "mono_base",
    ) -> Optional[str]:
        """
        Executes the 10-Stage Incremental Video Downscaling workflow:
          - Reduces Resolution by 50 px per turn (Stages 1–3),
          - Reduces Frame Rate by 5 FPS per turn (Stages 4–5),
          - Reduces BOTH Resolution (-50 px) & Frame Rate (-5 FPS) per turn (Stages 6–8),
          - Reduces BOTH in Monochrome / Black & White (Stages 9–10, after user consent
            or when `force_monochrome=True`).
          - Optionally follows up by encoding the fitted MP4 into NBSC Analog Video
            cassette audio (`30 Hz - 12 kHz`) when `auto_nbsc=True`.
        """
        cls.last_nbsc_wav_path = None

        def _maybe_run_nbsc(fitted_mp4: str) -> str:
            if not auto_nbsc or not fitted_mp4 or not os.path.isfile(fitted_mp4):
                return fitted_mp4
            from Reely_Core.NBSC_Plus.nbsc_protocol import get_preset
            from Reely_Core.Data_Archival.vault_tags import (
                build_nbsc_vault_filename,
                format_honest_nbsc_stem,
                normalize_fps_boost_method,
            )
            stem_n = os.path.splitext(os.path.basename(fitted_mp4))[0]
            p_obj = get_preset(nbsc_preset)
            is_movie = bool(nbsc_movie_mode)
            is_movie_v2 = bool(nbsc_movie_mode_v2)
            eff_mv2_transport = str(nbsc_movie_v2_transport or "mono_base").strip().lower()
            is_movie_any = bool(is_movie or is_movie_v2)
            eff_movie_ch2 = bool(is_movie and (not is_movie_v2) and nbsc_movie_detail_ch2)
            eff_audio_mode = "vbi_video_first" if is_movie_any else nbsc_audio_mode
            mv2_ch = 2 if eff_mv2_transport.startswith("stereo_") else 1
            init_ch = int(nbsc_channels) if nbsc_channels is not None else int(p_obj.channels)
            eff_ch = mv2_ch if is_movie_v2 else ((2 if eff_movie_ch2 else 1) if is_movie else (1 if eff_audio_mode == "channel_split_music_first" else (2 if init_ch >= 2 else 1)))
            if is_movie_v2:
                from Reely_Core.NBSC_Plus.tape_profiles import get_tape_profile

                _mv2_tier = str(nbsc_tape_type or ("worn_portable" if nbsc_encoding_mode == "worn_deck" else "type_i")).strip()
                _mv2_prof = get_tape_profile(_mv2_tier)
                init_w = int(_mv2_prof.codec_cfg.disp_w)
                init_h = int(_mv2_prof.codec_cfg.height)
                init_fps = float(_mv2_prof.native_fps)
            else:
                init_w = int(nbsc_width) if nbsc_width is not None else int(p_obj.width)
                init_h = int(nbsc_height) if nbsc_height is not None else int(p_obj.height)
                init_fps = float(nbsc_fps) if nbsc_fps is not None else float(p_obj.fps)
            honest_base = format_honest_nbsc_stem(
                stem_n,
                width=(init_w * 2) if (is_movie and not is_movie_v2) else init_w,
                height=init_h,
                fps=init_fps,
                channels=eff_ch,
                movie_mode=is_movie_any,
            )
            vault_name = build_nbsc_vault_filename(
                honest_base,
                tape_type=nbsc_tape_type,
                fps=init_fps,
                channels=eff_ch,
                audio_mode=eff_audio_mode,
            )
            nbsc_wav = os.path.join(output_dir, vault_name)
            if increment_callback:
                increment_callback(
                    cls.last_increment_count,
                    cls.last_increment_limit,
                    f"Crushed MP4 ready -> encoding NBSC+ ({(init_w * 2) if is_movie else init_w}x{init_h}) analog tape audio...",
                )
            enc_kw: Dict[str, Any] = {
                "preset": nbsc_preset,
                "color": nbsc_color and (not force_monochrome),
                "max_duration_sec": nbsc_max_duration_sec,
                "encoding_mode": nbsc_encoding_mode,
                "auto_crop_black_bars": bool(nbsc_auto_crop),
                "auto_rotate_vertical": bool(nbsc_auto_rotate_vertical),
                "width_override": nbsc_width,
                "height_override": nbsc_height,
                "fps_override": nbsc_fps,
                "channels_override": nbsc_channels,
                "bw_low_hz": nbsc_bw_low_hz,
                "bw_high_hz": nbsc_bw_high_hz,
                "clamp_realtime_fps": True,
                "movie_mode": is_movie,
                "movie_detail_ch2": eff_movie_ch2,
                "movie_res_mode": str(nbsc_movie_res_mode or "auto"),
                "movie_audio_mode": str(nbsc_movie_audio_mode or "fdm_4k_guarded"),
                "movie_mode_v2": is_movie_v2,
                "movie_v2_transport": eff_mv2_transport,
            }
            if nbsc_tape_type is not None:
                enc_kw.update(
                    {
                        "tape_type": nbsc_tape_type,
                        "audio_mode": eff_audio_mode,
                        "hs_samples_override": nbsc_hs_samples,
                        "porch_samples_override": nbsc_porch_samples,
                        "vbi_audio_key": "none" if is_movie_any else nbsc_vbi_audio_key,
                        "audio_cap_db": nbsc_audio_cap_db,
                        "override_empirical_limits": bool(nbsc_override_limits),
                    }
                )
            meta = NBSCVideoCodec.encode_video_to_nbsc_wav(
                fitted_mp4,
                nbsc_wav,
                **enc_kw,
            )
            real_w = int(meta.get("width", init_w))
            real_out_w = int(meta.get("output_width", (real_w * 2) if (is_movie and not is_movie_v2) else real_w))
            real_h = int(meta.get("dar_height", meta.get("height", init_h)) if is_movie_any else meta.get("height", init_h))
            base_fps_val = float(meta.get("fps", init_fps))
            is_vfr = bool(meta.get("variable_fps", False))
            real_fps = float(meta.get("effective_fps", base_fps_val)) if is_vfr else base_fps_val
            boost_code = (
                normalize_fps_boost_method(
                    meta.get("movie_v2_transport_name"),
                    auto_director=bool(meta.get("auto_director", False)),
                )
                if is_vfr
                else ""
            )
            real_ch = int(meta.get("channels", eff_ch))
            final_base = format_honest_nbsc_stem(
                stem_n,
                width=real_out_w,
                height=real_h,
                fps=real_fps,
                channels=real_ch,
                movie_mode=is_movie_any,
                variable_fps=is_vfr,
                base_fps=(base_fps_val if is_vfr else None),
                fps_boost_method=(boost_code or None),
            )
            final_vault = build_nbsc_vault_filename(
                final_base,
                tape_type=nbsc_tape_type,
                fps=real_fps,
                channels=real_ch,
                audio_mode=eff_audio_mode,
                variable_fps=is_vfr,
                base_fps=(base_fps_val if is_vfr else None),
                fps_boost_method=(boost_code or None),
            )
            final_nbsc_wav = os.path.join(output_dir, final_vault)
            if final_nbsc_wav != nbsc_wav and os.path.isfile(nbsc_wav):
                try:
                    os.replace(nbsc_wav, final_nbsc_wav)
                    nbsc_wav = final_nbsc_wav
                    meta["wav_path"] = nbsc_wav
                except OSError:
                    pass
            cls.last_nbsc_wav_path = meta.get("wav_path", nbsc_wav)
            if is_vfr:
                pct_inc = int(round((real_fps / max(0.01, base_fps_val) - 1.0) * 100.0)) if real_fps > base_fps_val else 0
                fps_txt = f"VFR {real_fps:.2f} FPS ({boost_code or 'vfr'}, base {base_fps_val:.2f}, +{pct_inc}%)"
            else:
                fps_txt = f"{base_fps_val:g} FPS"
            print(
                f"{GREEN}✔ NBSC Sequence Complete: {os.path.basename(cls.last_nbsc_wav_path)} "
                f"({real_w}x{real_h} @ {fps_txt}, {meta['duration_sec']:.1f}s @ "
                f"{meta.get('bw_low_hz', 35.0):.0f} Hz - {meta.get('bw_high_hz', 12000.0):.0f} Hz){RESET}"
            )
            return fitted_mp4

        if increment_limit is None:
            active_limit = cls.load_increment_limit_from_settings()
        else:
            active_limit = max(0, min(100, int(increment_limit)))

        cls.last_increment_count = 0
        cls.last_increment_limit = active_limit
        cls.last_stage_reached = 0

        limit_label = "Infinite (0)" if active_limit == 0 else f"{active_limit} increments max"
        if increment_callback:
            increment_callback(0, active_limit, "Initializing")

        orig_size = os.path.getsize(video_path)
        orig_dur = cls.estimate_tape_seconds(orig_size, baud=baud)
        orig_mins = orig_dur / 60.0
        base_name = os.path.splitext(os.path.basename(video_path))[0]
        vid_info = cls.probe_video(video_path)
        orig_fps = max(5.0, min(240.0, float(vid_info["fps"])))
        orig_w = max(128, int(vid_info["width"]))

        print("\n" + "=" * 72)
        print(f"🎬 10-STAGE INCREMENTAL VIDEO CRUSHER: {os.path.basename(video_path)}")
        print(f"  Original Video Specs  : {vid_info['width']}x{vid_info['height']} @ {vid_info['fps']} FPS")
        print(f"  Original File Size    : {orig_size:,} bytes ({orig_size/(1024*1024):.2f} MB)")
        print(f"  Est. Tape Audio Length: {int(orig_mins)}m {int(orig_dur%60):02d}s")
        print(f"  Increment Step Size   : -{RES_INCREMENT_PX}px Resolution / -{FPS_INCREMENT_STEP:g} FPS per turn")
        print(f"  Increment Limiter     : {limit_label}")
        print("=" * 72)

        def prompt_yn(question: str, default: str = "y") -> str:
            try:
                val = input(question).strip().lower()
                return val if val else default
            except (EOFError, KeyboardInterrupt):
                return default

        # Initial Duration Guardrail Checks (skip if user explicitly forced monochrome conversion)
        if not force_monochrome:
            if orig_dur <= SAFE_LIMIT_SEC:
                print(f"{GREEN}✔ Video fits comfortably within the 20-25 minute tape target! No downscaling needed.{RESET}")
                return _maybe_run_nbsc(video_path)

            if orig_dur <= BYPASS_LIMIT_SEC:
                print(f"{YELLOW}⚠️ Video is {orig_mins:.1f} mins (exceeds 20-25m target, but within 25-30m bypass).{RESET}")
                ans = prompt_yn("Use the 25-30 minute bypass limit without downscaling? [Y/n]: ", "y")
                if ans != "n":
                    return _maybe_run_nbsc(video_path)
            else:
                print(f"\n{RED}{BOLD}⚠️ TAPE LIMIT BREACHED: {orig_mins:.1f} MINUTES!{RESET}")
                print("This exceeds the 30-minute tape side limit and will not fit on a cassette.")
                ans = prompt_yn(f"\n{BOLD}Would you like to downscale the video to fit it onto the cassette? [Y/n]: {RESET}", "y")
                if ans == "n":
                    print(f"{YELLOW}Cancelled. The original video file has been kept completely untouched.{RESET}")
                    return None

        # Question 2: Automate downscaling?
        auto_ans = prompt_yn(f"\n{BOLD}Would you like to automate downscaling? [Y/n]: {RESET}", "y")
        automate = (auto_ans != "n")

        # Audio handling (recommendation: strip audio to prioritize visual frames)
        audio_ans = prompt_yn(
            f"{BOLD}Include audio or strip audio? [Recommended: strip to save bandwidth] (strip/keep): {RESET}",
            "strip"
        )
        strip_audio = (audio_ans != "keep")

        schedule = cls.build_10_stage_schedule(orig_w=orig_w, orig_fps=orig_fps)
        if force_monochrome:
            schedule = [s for s in schedule if s[1] == "mono"]

        print(f"\n{CYAN}Starting 10-Stage Incremental Downscale Workflow...{RESET}")
        print(f"  Mode              : {'Automated' if automate else 'Manual Increment-by-Increment'}")
        print(f"  Stages Configured : {len(schedule)} stages (-{RES_INCREMENT_PX}px width / -{FPS_INCREMENT_STEP:g} FPS per turn)")
        print(f"  Increment Limiter : {limit_label}")
        print(f"  Audio Track       : {'Removed (Recommended)' if strip_audio else 'Kept (24kbps Mono)'}")
        print(f"  Rolling Buffer    : Max {MAX_LOOP_FILES} loop files retained at once\n")

        rolling_loop_files: List[str] = []
        increment_count = 0
        successful_file: Optional[str] = None
        user_cancelled = False
        limit_reached = False
        mono_approved = force_monochrome
        prev_family: Optional[str] = None
        seen_params: set = set()

        for stage_num, family_key, stage_title, steps in schedule:
            if successful_file or user_cancelled or limit_reached:
                break

            # Handle transitions between variable families (Res -> FPS -> Combined -> Monochrome)
            if prev_family is not None and family_key != prev_family:
                if prev_family == "res" and family_key == "fps":
                    print(f"\n{YELLOW}ℹ️ Resolution-only increments (Stages 1-3) reached the 128p shape floor without fitting.{RESET}")
                    print(f"{YELLOW}   Deleting resolution-only loop files and switching to Frame Rate (-5 FPS/turn) stages...{RESET}\n")
                    cls.cleanup_files(rolling_loop_files)
                elif prev_family == "fps" and family_key == "both":
                    print(f"\n{YELLOW}ℹ️ Frame-rate-only increments (Stages 4-5) reached the 10-5 FPS floor without fitting.{RESET}")
                    print(f"{YELLOW}   Deleting frame-rate-only loop files and stepping down BOTH (-50px & -5 FPS/turn)...{RESET}\n")
                    cls.cleanup_files(rolling_loop_files)
                elif family_key == "mono" and not mono_approved:
                    cls.cleanup_files(rolling_loop_files)
                    print(f"\n{YELLOW}{BOLD}⚠️ Color incremental stages (Stages 1-8) still exceed the tape limit.{RESET}")
                    print("Stages 9-10 step the video down in Monochrome (Black & White) to save extra bandwidth.")
                    mono_ans = prompt_yn(
                        f"{BOLD}Would you like to convert the video to Monochrome (Black & White) to try fitting it? [Y/n]: {RESET}",
                        "y",
                    )
                    if mono_ans == "n":
                        user_cancelled = True
                        break
                    mono_approved = True
                    print()

            prev_family = family_key
            cls.last_stage_reached = stage_num
            print(f"{BOLD}{MAGENTA}--- {stage_title} ---{RESET}")

            for width, fps, crf, is_mono, desc in steps:
                param_key = (family_key, width, fps, crf, is_mono)
                if param_key in seen_params and len(steps) > 1:
                    continue
                seen_params.add(param_key)

                increment_count += 1
                cls.last_increment_count = increment_count
                lim_tag = f"{increment_count}/{active_limit}" if active_limit > 0 else f"{increment_count}/INF"

                if increment_callback:
                    increment_callback(increment_count, active_limit, f"Stage {stage_num}/{TOTAL_STAGES}: {desc}")

                loop_filename = f"{base_name}_loop_{increment_count}.mp4"
                loop_path = os.path.join(output_dir, loop_filename)

                print(f"[{BOLD}Increment #{lim_tag} | Stage {stage_num}/{TOTAL_STAGES}{RESET}] {desc}...")
                start_t = time.time()
                ok = cls.encode_pass(
                    video_path,
                    loop_path,
                    width=width,
                    fps=fps,
                    crf=crf,
                    strip_audio=strip_audio,
                    monochrome=is_mono
                )
                elapsed = time.time() - start_t

                if not ok or not os.path.isfile(loop_path):
                    print(f"  {RED}✘ Encoding pass failed.{RESET}")
                    continue

                new_sz = os.path.getsize(loop_path)
                new_dur = cls.estimate_tape_seconds(new_sz, baud=baud)
                new_mins = new_dur / 60.0

                print(
                    f"  ✔ Output: {new_sz:,} bytes ({new_sz/1024:.1f} KB) in {elapsed:.1f}s -> "
                    f"Est. Tape: {BOLD}{int(new_mins)}m {int(new_dur%60):02d}s{RESET} "
                    f"(Increments Taken: {BOLD}{increment_count}{RESET})"
                )

                # Enforce rolling 5-file buffer limit by pruning the oldest loop file
                rolling_loop_files.append(loop_path)
                if len(rolling_loop_files) > MAX_LOOP_FILES:
                    oldest = rolling_loop_files.pop(0)
                    if os.path.isfile(oldest) and oldest != loop_path:
                        try:
                            os.remove(oldest)
                        except OSError:
                            pass

                # 1. Check if video now fits within the 25-minute safe target
                if new_dur <= SAFE_LIMIT_SEC:
                    print(
                        f"\n{GREEN}{BOLD}🎉 SUCCESS on Increment #{increment_count} (Stage {stage_num}/{TOTAL_STAGES})! "
                        f"Fits before the first breach ({int(new_mins)}m {int(new_dur%60):02d}s <= 25 mins)!{RESET}"
                    )
                    successful_file = loop_path
                    break

                # 2. Check if Increment Limiter has been reached on this turn
                if active_limit > 0 and increment_count >= active_limit:
                    limit_reached = True
                    print(
                        f"\n{YELLOW}{BOLD}⚠️ INCREMENT LIMIT REACHED: "
                        f"{increment_count}/{active_limit} increments taken!{RESET}"
                    )
                    if new_dur <= BYPASS_LIMIT_SEC:
                        print(
                            f"{GREEN}{BOLD}✔ Current file ({int(new_mins)}m {int(new_dur%60):02d}s) is within the "
                            f"25-30m tape breach limit -> Automatically saving file!{RESET}"
                        )
                        successful_file = loop_path
                    else:
                        print(
                            f"Current file is {int(new_mins)}m {int(new_dur%60):02d}s "
                            f"(exceeds the 30-minute tape breach limit)."
                        )
                        lim_ans = prompt_yn(
                            f"{BOLD}Increment limit ({active_limit}) reached. Would you like to delete the file "
                            f"or save the current incremented file anyway? (delete/save): {RESET}",
                            "delete",
                        )
                        if lim_ans in ("save", "s", "n", "keep"):
                            print(f"{GREEN}Saving latest incremented file at user request...{RESET}")
                            successful_file = loop_path
                        else:
                            print(f"{YELLOW}Deleting temporary loop files as requested...{RESET}")
                            user_cancelled = True
                    break

                # 3. Check if video fits within the 25-30 minute bypass window (before hitting limit)
                if new_dur <= BYPASS_LIMIT_SEC:
                    print(
                        f"\n{YELLOW}{BOLD}✔ Fits within the 25-30 minute bypass limit "
                        f"({int(new_mins)}m {int(new_dur%60):02d}s) on Increment #{increment_count}.{RESET}"
                    )
                    if automate:
                        print(f"{GREEN}Automated target achieved within the bypass window!{RESET}")
                        successful_file = loop_path
                        break
                    else:
                        use_bp = prompt_yn("Fits 25-30m bypass. Keep this file? [Y/n to keep stepping]: ", "y")
                        if use_bp != "n":
                            successful_file = loop_path
                            break

                # 4. Manual mode increment-by-increment confirmation
                if not automate:
                    cont = prompt_yn(
                        f"  [Increment #{increment_count}] Still {new_mins:.1f} mins. "
                        f"Continue to next increment (-50px / -5 FPS)? [Y/n]: ",
                        "y",
                    )
                    if cont == "n":
                        user_cancelled = True
                        break

        # Finalize winning candidate or clean up all loops on failure
        clean_base = base_name[:-8] if base_name.endswith("_crushed") else base_name
        final_path = os.path.join(output_dir, f"{clean_base}_crushed.mp4")
        if os.path.abspath(final_path) == os.path.abspath(video_path):
            final_path = os.path.join(output_dir, f"{base_name}_crushed.mp4")

        if successful_file and os.path.isfile(successful_file):
            if os.path.isfile(final_path) and os.path.abspath(final_path) != os.path.abspath(video_path):
                try:
                    os.remove(final_path)
                except OSError:
                    pass
            os.rename(successful_file, final_path)
            cls.cleanup_files(rolling_loop_files, keep_file=final_path)

            final_sz = os.path.getsize(final_path)
            final_dur = cls.estimate_tape_seconds(final_sz, baud=baud)
            final_info = cls.probe_video(final_path)

            if increment_callback:
                increment_callback(
                    increment_count,
                    active_limit,
                    f"Completed in {increment_count} increment(s) (Stage {cls.last_stage_reached}/{TOTAL_STAGES})",
                )

            print(f"\n{GREEN}{BOLD}✔ FINAL PLAYABLE VIDEO CREATED: {os.path.basename(final_path)}{RESET}")
            print(f"  Location         : {final_path}")
            print(f"  Dimensions       : {final_info['width']}x{final_info['height']} @ {final_info['fps']} FPS (Standard Playable MP4)")
            print(f"  File Size        : {final_sz:,} bytes ({final_sz/1024:.1f} KB)")
            print(f"  Tape Time        : {int(final_dur//60)}m {int(final_dur%60):02d}s on cassette")
            print(f"  Increments Taken : {increment_count} (Stage {cls.last_stage_reached}/{TOTAL_STAGES} | Limiter: {limit_label})")
            print(f"{CYAN}The original video '{os.path.basename(video_path)}' remains completely intact.{RESET}")

            if interactive:
                prev_ans = prompt_yn(f"\n{BOLD}Would you like to preview/watch '{os.path.basename(final_path)}' now? [y/N]: {RESET}", "n")
                if prev_ans == "y":
                    cls.preview_video(final_path)

            return _maybe_run_nbsc(final_path)
        else:
            if increment_callback:
                increment_callback(
                    increment_count,
                    active_limit,
                    f"Stopped after {increment_count} increment(s) (Loop files cleaned)",
                )
            print(f"\n{RED}{BOLD}✘ Video was not fitted to cassette (Increments taken: {increment_count}).{RESET}")
            print(f"{YELLOW}Deleting all temporary loop files and any incomplete output...{RESET}")
            cls.cleanup_files(rolling_loop_files)
            if os.path.isfile(final_path) and limit_reached:
                try:
                    os.remove(final_path)
                except OSError:
                    pass
            print(f"{GREEN}✔ Clean-up complete. Original file '{os.path.basename(video_path)}' is preserved untouched.{RESET}")
            return None


# =====================================================================
# IMAGE SUPPORT & EXTENDED FORMAT CONVERSION / PRESERVATION MANAGER
# =====================================================================

class ImageAndFormatManager:
    """
    Handles still-image formats (`.png`, `.jpg`, `.jpeg`, `.bmp`, `.webp`,
    `.tiff`, `.tga`, `.ppm`, `.ico`, `.svg`, `.avif`, `.heic`) and classifies
    extended file formats across the workspace.

    Supports two user-selectable strategies:
      1. Keep Original Format (Bit-Exact): Preserves the exact original file
         untouched for 100% lossless archival on cassette.
      2. Convert for Simplicity / Tape Fit: Uses `ffmpeg` to convert heavy or
         uncompressed image formats (`.bmp`, `.tiff`, `.tga`, `.ppm`, `.webp`,
         `.svg`, `.png`) into a compact, universally viewable `.jpg` (or `.png`),
         applying `-50px` incremental resolution scaling if an oversized image
         exceeds cassette duration limits.
    """

    IMAGE_EXTS: Tuple[str, ...] = (
        ".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tiff", ".tif",
        ".tga", ".ppm", ".pgm", ".pbm", ".ico", ".svg", ".avif", ".heic"
    )
    RETRO_EXTS: Tuple[str, ...] = (
        ".prg", ".sid", ".tap", ".t64", ".p00", ".d64", ".crt",
        ".tzx", ".z80", ".sna", ".scr", ".cdt", ".dsk",
        ".cas", ".rom", ".mx1", ".mx2", ".xex", ".atr", ".car",
        ".uef", ".ssd", ".bas", ".bin", ".po", ".do"
    )
    AUDIO_EXTS: Tuple[str, ...] = (".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aac", ".opus")
    ARCHIVE_EXTS: Tuple[str, ...] = (".zip", ".tar", ".gz", ".7z", ".xz", ".bz2", ".tgz")
    DOC_EXTS: Tuple[str, ...] = (
        ".txt", ".md", ".json", ".csv", ".xml", ".yaml", ".yml",
        ".pdf", ".html", ".htm", ".py", ".sh", ".c", ".h", ".cpp", ".asm", ".ini", ".cfg"
    )

    @classmethod
    def is_image_file(cls, file_path: str) -> bool:
        """Returns True if `file_path` is a supported still-image or vector graphic format."""
        return file_path.lower().endswith(cls.IMAGE_EXTS)

    @classmethod
    def is_retro_file(cls, file_path: str) -> bool:
        """Returns True if `file_path` is a retro / cassette-originating program or image."""
        return file_path.lower().endswith(cls.RETRO_EXTS)

    @classmethod
    def classify_file(cls, file_path: str) -> Tuple[str, str]:
        """
        Returns a `(short_badge, category_description)` tuple for any file so
        the CLI and GUI can clearly label all supported formats.
        """
        low = file_path.lower()
        if VideoCrusher.is_video_file(low):
            return "VIDEO", "Video / Animation"
        if cls.is_image_file(low):
            return "IMAGE", "Still Image / Graphic"
        if cls.is_retro_file(low):
            return "RETRO", "Cassette / Retro Program"
        if low.endswith(cls.AUDIO_EXTS):
            return "AUDIO", "Audio Stream"
        if low.endswith(cls.ARCHIVE_EXTS):
            return "ARCHIVE", "Compressed Archive"
        if low.endswith(cls.DOC_EXTS):
            return "DOC", "Document / Source Code"
        return "DATA", "Binary Data Payload"

    @staticmethod
    def probe_image(image_path: str) -> Dict[str, Any]:
        """Inspects an image's pixel dimensions and format via `ffprobe`."""
        info: Dict[str, Any] = {
            "width": 0,
            "height": 0,
            "ext": os.path.splitext(image_path)[1].lower(),
            "size": os.path.getsize(image_path) if os.path.isfile(image_path) else 0,
        }
        ffprobe = shutil.which("ffprobe")
        if not ffprobe or not os.path.isfile(image_path):
            return info
        cmd = [
            ffprobe, "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height",
            "-of", "json",
            image_path,
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=4)
            if res.returncode == 0:
                streams = json.loads(res.stdout).get("streams", [])
                if streams:
                    info["width"] = int(streams[0].get("width", 0))
                    info["height"] = int(streams[0].get("height", 0))
        except Exception:
            pass
        return info

    @classmethod
    def convert_image_simple(
        cls,
        image_path: str,
        output_dir: str,
        target_ext: str = ".jpg",
        max_width: Optional[int] = None,
        monochrome: bool = False,
        quality: int = 5,
    ) -> Optional[str]:
        """
        Converts an image into a simplified, compact format (`.jpg` or `.png`)
        in `output_dir` while keeping the original image file untouched.
        """
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg or not os.path.isfile(image_path):
            return None

        base_name = os.path.splitext(os.path.basename(image_path))[0]
        clean_base = base_name[:-7] if base_name.endswith("_simple") else base_name
        if not target_ext.startswith("."):
            target_ext = "." + target_ext
        out_path = os.path.join(output_dir, f"{clean_base}_simple{target_ext.lower()}")
        if os.path.abspath(out_path) == os.path.abspath(image_path):
            out_path = os.path.join(output_dir, f"{base_name}_converted{target_ext.lower()}")

        filters: List[str] = []
        if max_width and max_width > 0:
            filters.append(f"scale='min({max_width},iw)':-1:flags=lanczos")
        if monochrome:
            filters.append("hue=s=0")

        cmd = [ffmpeg, "-y", "-i", image_path]
        if filters:
            cmd.extend(["-vf", ",".join(filters)])
        if target_ext.lower() in (".jpg", ".jpeg"):
            cmd.extend(["-q:v", str(max(2, min(31, quality)))])
        cmd.extend(["-frames:v", "1", out_path])

        try:
            res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
            if res.returncode == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
                return out_path
        except Exception:
            pass
        return None

    @classmethod
    def process_image_workflow(
        cls,
        image_path: str,
        output_dir: str,
        baud: int = 1200,
        simplify_by_default: Optional[bool] = None,
        interactive: bool = True,
        force_convert: bool = False,
    ) -> str:
        """
        Interactive / automated workflow for preparing an image file for cassette:
          - Allows keeping the original image format untouched (bit-exact) OR
            converting heavy/uncompressed formats (`.bmp`, `.tiff`, `.png`, `.webp`, `.svg`)
            into a compact `.jpg` for faster tape transfer.
          - If an image is so large that its tape duration exceeds the 25-minute target,
            steps resolution down in `-50px` increments until it fits.
        """
        if not os.path.isfile(image_path):
            return image_path

        info = cls.probe_image(image_path)
        orig_sz = info["size"]
        orig_dur = VideoCrusher.estimate_tape_seconds(orig_sz, baud=baud)
        ext = info["ext"]

        if force_convert:
            simplify_by_default = True
        elif simplify_by_default is None and os.path.isfile(SETTINGS_PATH):
            try:
                with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                if isinstance(cfg, dict) and cfg.get("simplify_images"):
                    simplify_by_default = True
            except Exception:
                pass

        print(f"\n🖼️ IMAGE FORMAT HANDLER: {os.path.basename(image_path)}")
        dim_str = f"{info['width']}x{info['height']}" if info["width"] else "Vector/Raw"
        print(f"  Format & Dimensions : {ext.upper()} ({dim_str}) | {orig_sz:,} bytes")
        print(f"  Est. Tape Duration  : {int(orig_dur // 60)}m {int(orig_dur % 60):02d}s at {baud} baud")

        if simplify_by_default:
            choice = "convert"
        elif not interactive:
            choice = "keep"
        elif orig_dur <= SAFE_LIMIT_SEC and ext in (".jpg", ".jpeg"):
            print(f"{GREEN}✔ Compact JPEG fits within tape target ({orig_dur:.1f}s). Keeping original.{RESET}")
            return image_path
        else:
            try:
                ans = input(
                    "Keep original image format or convert for simplicity/compactness (.jpg)? (keep/convert) [default: keep]: "
                ).strip().lower()
            except (EOFError, KeyboardInterrupt):
                ans = "keep"
            choice = "convert" if ans in ("convert", "c", "simple", "jpg", "y") else "keep"

        if choice == "keep" and orig_dur <= BYPASS_LIMIT_SEC:
            print(f"{GREEN}✔ Keeping original image '{os.path.basename(image_path)}' untouched.{RESET}")
            return image_path

        # Convert to compact JPEG (and step down by -50px if needed to fit tape)
        curr_w = info["width"] if info["width"] > 0 else 1280
        converted = cls.convert_image_simple(image_path, output_dir, target_ext=".jpg", max_width=curr_w, quality=5)
        if not converted:
            return image_path

        new_sz = os.path.getsize(converted)
        new_dur = VideoCrusher.estimate_tape_seconds(new_sz, baud=baud)
        while new_dur > SAFE_LIMIT_SEC and curr_w > 160:
            curr_w = max(160, curr_w - RES_INCREMENT_PX)
            converted_next = cls.convert_image_simple(
                image_path, output_dir, target_ext=".jpg", max_width=curr_w, quality=7
            )
            if not converted_next:
                break
            converted = converted_next
            new_sz = os.path.getsize(converted)
            new_dur = VideoCrusher.estimate_tape_seconds(new_sz, baud=baud)

        print(
            f"{GREEN}✔ Simplified image ready: {os.path.basename(converted)} "
            f"({new_sz:,} B -> {int(new_dur // 60)}m {int(new_dur % 60):02d}s on tape){RESET}"
        )
        return converted


# =====================================================================
# NBSC ("NTSC BY SOUND") ANALOG-HYBRID VIDEO CODEC & DECK SIMULATOR
# =====================================================================

_RETRO_EXPORTS = (
    "MOS6510CPU",
    "MOS6581SID",
    "RetroGameManager",
    "MysteryCassetteSandbox",
)
_NBSC_CODEC_EXPORTS = (
    "NBSCVideoCodec",
    "CassetteTapeSimulator",
)
_SID_CONVERTER_EXPORTS = (
    "C64_SID_FREQ_TABLE",
    "C64_SID_REGISTER_LUT",
    "HardwareStressMode",
    "MIDINoteEvent",
    "MIDITranscriber",
    "MIDIToSIDCompiler",
    "ModernToRetroMusicTranslator",
    "SIDAudioPreprocessor",
)
_NBSC_LIVE_EXPORTS = (
    "NBSCLiveSession",
    "NBSCPlaybackBuffer",
    "NBSCStreamDecoder",
    "NBSCWavLiveFeeder",
)


def __getattr__(name: str):
    """Lazily re-export optional packet classes only when their packet is enabled."""
    from Reely_Core.core.packet_registry import is_packet_enabled_in_config

    if name in _NBSC_CODEC_EXPORTS:
        if not is_packet_enabled_in_config("NBSC_Plus"):
            return None
        try:
            import Reely_Core.NBSC_Plus.nbsc_codec as _nc
            val = getattr(_nc, name)
        except ImportError:
            val = None
        globals()[name] = val
        return val
    if name in _RETRO_EXPORTS:
        if not is_packet_enabled_in_config("Retro_Emu"):
            return None
        try:
            import Reely_Core.Retro_Emu.sid_emulator as _re
            val = getattr(_re, name)
        except ImportError:
            val = None
        globals()[name] = val
        return val
    if name in _SID_CONVERTER_EXPORTS:
        if not is_packet_enabled_in_config("Music"):
            return None
        try:
            import Reely_Core.Music.sid_converter as _sc
            val = getattr(_sc, name)
        except ImportError:
            val = None
        globals()[name] = val
        return val
    if name in _NBSC_LIVE_EXPORTS:
        if not is_packet_enabled_in_config("NBSC_Plus"):
            return None
        try:
            import Reely_Core.NBSC_Plus.nbsc_live as _nl
            val = getattr(_nl, name)
        except ImportError:
            val = None
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "VideoCrusher",
    "NBSCVideoCodec",
    "CassetteTapeSimulator",
    "NBSCLiveSession",
    "NBSCStreamDecoder",
    "NBSCPlaybackBuffer",
    "NBSCWavLiveFeeder",
    "ImageAndFormatManager",
    "MOS6510CPU",
    "MOS6581SID",
    "RetroGameManager",
    "MysteryCassetteSandbox",
    "C64_SID_FREQ_TABLE",
    "C64_SID_REGISTER_LUT",
    "HardwareStressMode",
    "SIDAudioPreprocessor",
    "MIDINoteEvent",
    "MIDITranscriber",
    "MIDIToSIDCompiler",
    "ModernToRetroMusicTranslator",
]
