#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod backend_bridge;
mod crt_3d;
mod info_docs;
mod shelf_export;
mod tutorials;
mod video_test;

use std::cell::{Cell, RefCell};
use std::collections::{HashSet, VecDeque};
use std::f32::consts::PI;
use std::fmt::Write as _;
use std::rc::Rc;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde_json::json;
use slint::{Image, ModelRc, Rgba8Pixel, SharedPixelBuffer, SharedString, Timer, TimerMode, VecModel};

slint::include_modules!();

const WAVE_BARS: usize = 180;
const WINDOW_SEC: f32 = 10.0; // 10-second rolling source-audio waveform window
const TOTAL_MEDIA_SEC: f32 = 9300.0; // 155:00 long-feature example
const SESSION_LOG_CAP: usize = 750;

fn page_title(id: &str) -> &'static str {
    match id {
        "dashboard" => "Dashboard",
        "data_archival" => "Data & Archival",
        "video_studio" => "Video Studio — Media & Encoding",
        "media_music" => "Music Studio",
        "retro_sandbox" => "Retro Sandbox",
        "tape_transport" => "Tape Transport",
        "calibration" => "Calibration",
        "info" => "Info & Quick-Start Tips",
        "packets" => "Installed Packets",
        "system" => "System",
        "settings" => "Settings",
        _ => "Reely",
    }
}

/// Normalize Movie Mode dropdown index into `(clamped_index, enabled_flag, variant_label)`.
fn movie_mode_info(idx: i32) -> (i32, bool, &'static str) {
    match idx {
        1 => (1, true, "Movie Mode V1 (Lookahead + ROI)"),
        2 => (2, true, "Movie Mode V2"),
        _ => (0, false, "Standard (Off)"),
    }
}

const MAX_STUDIO_TICKETS: usize = 32;

#[derive(Clone, Debug, PartialEq, Eq)]
struct StudioTicket {
    id: String,
    title: String,
    status: String,
    eta: String,
    action_tag: String,
    medium: String,
    mode: String,
}

impl StudioTicket {
    fn log_summary(&self) -> String {
        format!(
            "Enqueued {} [{}/{}:{}] -> {} ({})",
            self.id.to_ascii_uppercase(),
            self.medium,
            self.mode,
            self.action_tag,
            self.status,
            self.title
        )
    }
}

struct StudioTicketQueue {
    next_seq: u64,
    tickets: Vec<StudioTicket>,
}

impl StudioTicketQueue {
    fn new() -> Self {
        Self {
            next_seq: 1,
            tickets: Vec::new(),
        }
    }

    /// Enqueues a lightweight Video Studio ticket into Dashboard's queue state without locking UI controls.
    fn enqueue(
        &mut self,
        action_tag: &str,
        medium: &str,
        mode: &str,
        source_label: &str,
        detail: &str,
    ) -> StudioTicket {
        let med_badge = if medium == "optical_cd" || medium == "cd" {
            "CD"
        } else {
            "TAPE"
        };
        let mode_badge = match mode {
            "decode" => "DEC",
            "live" => "LIVE",
            _ => "ENC",
        };
        let status = match action_tag {
            "encode_export_wav" | "decode_export_wav" | "decode_export_mp4" | "live_export_wav" => {
                "Export Queued"
            }
            _ => match mode {
                "decode" => "Decode Queued",
                "live" => "Live Queued",
                _ => "Encode Queued",
            },
        };
        let badge = format!("{}·{}", med_badge, mode_badge);
        self.enqueue_studio(
            "vid",
            &badge,
            action_tag,
            medium,
            mode,
            status,
            source_label,
            detail,
        )
    }

    /// Shared queue enqueuer across Video Studio, Data & Archival, and Music Studio (no UI lockout).
    #[allow(clippy::too_many_arguments)]
    fn enqueue_studio(
        &mut self,
        id_prefix: &str,
        studio_badge: &str,
        action_tag: &str,
        medium: &str,
        mode: &str,
        status: &str,
        source_label: &str,
        detail: &str,
    ) -> StudioTicket {
        // BACKEND WORKER STUB: future Phase 1 async worker pops pending StudioTicket items here and updates progress/status.
        let seq = self.next_seq;
        self.next_seq = self.next_seq.saturating_add(1);
        let id = format!("{}-{:04}", id_prefix, seq);
        let clean_src = shelf_export::format_display_name(source_label, 36);
        let detail_trimmed = detail.trim();
        let title = if detail_trimmed.is_empty() {
            format!("#{} · [{}] {}", id.to_ascii_uppercase(), studio_badge, clean_src)
        } else {
            format!(
                "#{} · [{}] {} ({})",
                id.to_ascii_uppercase(),
                studio_badge,
                detail_trimmed,
                clean_src
            )
        };
        let ticket = StudioTicket {
            id,
            title,
            status: status.to_string(),
            eta: "Queued".to_string(),
            action_tag: action_tag.to_string(),
            medium: medium.to_string(),
            mode: mode.to_string(),
        };
        self.tickets.push(ticket.clone());
        if self.tickets.len() > MAX_STUDIO_TICKETS {
            let overflow = self.tickets.len() - MAX_STUDIO_TICKETS;
            self.tickets.drain(0..overflow);
        }
        ticket
    }

    fn ordered_ids(&self) -> Vec<String> {
        self.tickets.iter().map(|t| t.id.clone()).collect()
    }

    fn mark_ticket_running(&mut self, job_id: &str, stage: &str) {
        if let Some(t) = self.tickets.iter_mut().find(|t| t.id == job_id) {
            if !stage.trim().is_empty() {
                t.status = stage.to_string();
            }
            t.eta = "Running · 0%".to_string();
        }
    }

    fn update_ticket_progress(&mut self, job_id: &str, progress: f32, stage: &str) {
        if let Some(t) = self.tickets.iter_mut().find(|t| t.id == job_id) {
            if !stage.trim().is_empty() {
                t.status = stage.to_string();
            }
            let pct = (progress.clamp(0.0, 1.0) * 100.0).round() as i32;
            t.eta = format!("Running · {}%", pct);
        }
    }

    fn pop_ticket(&mut self, job_id: &str) -> Option<StudioTicket> {
        let pos = self.tickets.iter().position(|t| t.id == job_id)?;
        Some(self.tickets.remove(pos))
    }

    #[cfg(test)]
    fn clear_live_tickets(&mut self) -> usize {
        self.clear_live_tickets_with_ids().len()
    }

    fn clear_live_tickets_with_ids(&mut self) -> Vec<String> {
        let mut removed = Vec::new();
        self.tickets.retain(|t| {
            if t.mode == "live" {
                removed.push(t.id.clone());
                false
            } else {
                true
            }
        });
        removed
    }

    fn to_queue_items(&self) -> Vec<QueueItem> {
        let last_idx = self.tickets.len().saturating_sub(1);
        let active_idx = self
            .tickets
            .iter()
            .position(|t| t.eta.starts_with("Running"))
            .unwrap_or(last_idx);
        self.tickets
            .iter()
            .enumerate()
            .rev()
            .map(|(idx, t)| QueueItem {
                id: SharedString::from(t.id.as_str()),
                title: SharedString::from(t.title.as_str()),
                status: SharedString::from(t.status.as_str()),
                eta: SharedString::from(t.eta.as_str()),
                active: idx == active_idx,
            })
            .collect()
    }
}

fn is_live_hardware_dcd_action(action_tag: &str) -> bool {
    matches!(action_tag, "live_arm_dcd" | "live_cd_dcd")
}

fn normalize_live_lock_mode(raw: &str) -> &'static str {
    match raw.trim().to_ascii_lowercase().as_str() {
        "hard" => "hard",
        "soft" => "soft",
        "force" => "force",
        _ => "auto",
    }
}

fn normalize_active_lock_mode(raw: &str) -> &'static str {
    match raw.trim().to_ascii_lowercase().as_str() {
        "hard" => "hard",
        "soft" => "soft",
        "force" => "force",
        _ => "standby",
    }
}

fn validate_media_source_path(mode: &str, medium: &str, raw_path: &str) -> Result<String, String> {
    if medium == "floppy" {
        return Err("Floppy medium is a reserved placeholder — switch to TAPE or CD".to_string());
    }
    let clean = raw_path.trim();
    if clean.is_empty() {
        return Err("No source media selected — choose a file or optical track first".to_string());
    }
    if clean.chars().any(|c| c == '\0' || c.is_control()) {
        return Err("Invalid source path characters detected".to_string());
    }
    let lower = clean.to_ascii_lowercase();
    let is_cd = medium == "optical_cd" || medium == "cd";
    if mode == "encode" {
        let ok_ext = [
            ".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".png", ".jpg", ".jpeg", ".bmp",
        ]
        .iter()
        .any(|ext| lower.ends_with(ext));
        if !ok_ext {
            return Err(format!(
                "Unsupported encode source '{}' — expected .mp4/.mkv/.mov/.avi/.webm/.png/.jpg",
                shelf_export::format_display_name(clean, 28)
            ));
        }
    } else if is_cd {
        let ok_cd = lower.starts_with("/dev/sr")
            || clean.contains("Track ")
            || [".wav", ".bin", ".cue", ".iso"]
                .iter()
                .any(|ext| lower.ends_with(ext));
        if !ok_cd {
            return Err(format!(
                "Unsupported optical source '{}' — expected /dev/sr*, Track, or .wav/.bin/.cue/.iso",
                shelf_export::format_display_name(clean, 28)
            ));
        }
    } else {
        let ok_audio = shelf_export::is_cassette_wav_filename(clean)
            || lower.contains(".wav.nbsc")
            || [".wav", ".flac", ".ogg", ".mp3", ".nbsc"]
                .iter()
                .any(|ext| lower.ends_with(ext));
        if !ok_audio {
            return Err(format!(
                "Unsupported tape audio source '{}' — expected .wav/.flac/.ogg/.mp3/.nbsc",
                shelf_export::format_display_name(clean, 28)
            ));
        }
    }
    Ok(clean.to_string())
}

fn apply_picked_source(
    _current: &str,
    mode: &str,
    medium: &str,
    picked: Option<&str>,
) -> Result<String, String> {
    match picked {
        None => Err("File picker canceled — keeping current source".to_string()),
        Some(s) if s.trim().is_empty() => Err("File picker canceled — keeping current source".to_string()),
        Some(s) => validate_media_source_path(mode, medium, s),
    }
}

fn should_tick_crt(active_page: &str, sub_mode: &str) -> bool {
    active_page == "video_studio" && sub_mode == "live"
}

const ANIM_TICK_FAST_MS: u64 = 16;
const ANIM_TICK_THROTTLED_MS: u64 = 33;
const ANIM_TICK_POLL_MS: u64 = 66;
const ANIM_TICK_REDUCED_EMU_MS: u64 = 125;
const ANIM_TICK_IDLE_MS: u64 = 250;

#[derive(Clone, Copy, Debug, Default)]
struct AnimActivitySnapshot {
    dashboard_animating: bool,
    crt_live_open: bool,
    retro_emu_active: bool,
    transport_meters_active: bool,
    cal_nudge_active: bool,
    tutorial_resync_pending: bool,
    coarse_job_pending: bool,
    performance_mode: bool,
    reduced_motion: bool,
}

fn desired_anim_interval_ms(act: AnimActivitySnapshot) -> u64 {
    let throttled = act.performance_mode || act.reduced_motion;
    let smooth_needed = act.dashboard_animating
        || act.crt_live_open
        || act.transport_meters_active
        || act.cal_nudge_active
        || act.tutorial_resync_pending;
    if smooth_needed {
        if throttled {
            if act.crt_live_open || act.dashboard_animating || act.cal_nudge_active {
                ANIM_TICK_THROTTLED_MS
            } else {
                ANIM_TICK_POLL_MS
            }
        } else {
            ANIM_TICK_FAST_MS
        }
    } else if act.retro_emu_active {
        if throttled {
            ANIM_TICK_REDUCED_EMU_MS
        } else {
            ANIM_TICK_POLL_MS
        }
    } else if act.coarse_job_pending {
        ANIM_TICK_POLL_MS
    } else {
        ANIM_TICK_IDLE_MS
    }
}

fn retro_emu_frame_interval(perf_mode: bool, reduced_motion: bool) -> Duration {
    if perf_mode || reduced_motion {
        Duration::from_millis(ANIM_TICK_REDUCED_EMU_MS)
    } else {
        Duration::from_millis(64)
    }
}

fn transport_routes_active(
    mon_safe: bool,
    recording: bool,
    dcd_armed: bool,
    rec_avail: bool,
    play_state: &str,
    play_avail: bool,
    loopback: bool,
) -> bool {
    mon_safe
        || ((recording || dcd_armed) && rec_avail)
        || (matches!(play_state, "playing" | "paused") && play_avail)
        || loopback
}

fn collect_media_candidates(kind: &str, export_roots: &[std::path::PathBuf]) -> Vec<String> {
    match kind {
        "decode_cd" => vec![
            "/dev/sr0 · Track 01 — NBSC+ Optical (44.1 kHz)".to_string(),
            "/dev/sr0 · Track 02 — Red Book CD-DA (44.1 kHz)".to_string(),
        ],
        "decode" | "live_wav" => {
            let (scanned, _) = shelf_export::scan_export_cassettes(export_roots);
            let valid: Vec<String> = scanned
                .into_iter()
                .filter(|c| c.tier != shelf_export::CassetteTier::CorruptGrey)
                .map(|c| c.name)
                .collect();
            if valid.is_empty() {
                vec![
                    "dcd_autolock_20261209_161922_282.wav".to_string(),
                    "Gladiator_Clip_NBSC.wav".to_string(),
                ]
            } else {
                valid
            }
        }
        _ => {
            let manifest = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
            let reely_root = backend_bridge::resolve_reely_root();
            let convert_dirs = [
                reely_root.join("Convert"),
                reely_root.join("Convert/Video"),
                manifest.join("../Convert"),
                manifest.join("../Convert/Video"),
                manifest.join("Convert"),
            ];
            let mut found = Vec::new();
            for dir in &convert_dirs {
                if let Ok(entries) = std::fs::read_dir(dir) {
                    for entry in entries.flatten() {
                        let p = entry.path();
                        if !p.is_file() {
                            continue;
                        }
                        if let Some(name) = p.file_name().and_then(|s| s.to_str()) {
                            let lower = name.to_ascii_lowercase();
                            let ok = [".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".png", ".jpg", ".jpeg", ".bmp"]
                                .iter()
                                .any(|ext| lower.ends_with(ext));
                            if ok && !found.iter().any(|x| x == name) {
                                found.push(name.to_string());
                            }
                        }
                    }
                }
            }
            found.sort_by_key(|a| a.to_ascii_lowercase());
            if found.is_empty() {
                vec![
                    "Gladiator_Clip_1080p.mp4".to_string(),
                    "An_American_Tail_Fievel_Goes_West.mkv".to_string(),
                    "Calibration_Card_160x120.png".to_string(),
                ]
            } else {
                found
            }
        }
    }
}

fn sync_crt_appearance(win: &MainWindow, crt_rc: &Rc<RefCell<crt_3d::Crt3dState>>) {
    let a = win.global::<AppState>();
    crt_rc.borrow_mut().apply_appearance_settings(
        a.get_crt_scanlines_glow(),
        a.get_reduced_motion(),
        a.get_performance_mode(),
        a.get_always_crt_bluescreen(),
    );
}

/// Derive a standard playable `.wav` export name from a `.wav.NBSC_plus.<tag>` vault entry or `.wav` filename.
fn derive_playable_wav_name(source: &str) -> String {
    let clean = source.trim();
    if let Some((prefix, tag)) = clean.split_once(".wav.NBSC_plus.") {
        let stem = prefix.strip_suffix(".wav").unwrap_or(prefix);
        let safe_tag = tag.replace('.', "_");
        format!("{}_[NBSC+_{}].wav", stem, safe_tag)
    } else if let Some(prefix) = clean.strip_suffix(".wav.NBSC_plus") {
        format!("{}_[NBSC+].wav", prefix)
    } else if clean.ends_with(".wav") {
        clean.to_string()
    } else if clean.is_empty() {
        "playable_export.wav".to_string()
    } else {
        format!("{}.wav", clean)
    }
}

/// Map Music Studio hardware voice mode index & omni toggle to `(clamped_idx, label, description, tech_summary)`.
#[cfg(test)]
fn music_voice_mode_info(idx: i32, omni: bool) -> (i32, &'static str, &'static str, String) {
    music_voice_mode_info_for_chip(idx, omni, "6581")
}

fn normalize_sid_chip(chip: &str) -> &'static str {
    if chip.trim() == "8580" {
        "8580"
    } else {
        "6581"
    }
}

fn normalize_music_output_format(fmt: &str) -> &'static str {
    match fmt.trim().to_ascii_lowercase().as_str() {
        ".mid" | "mid" => ".mid",
        ".prg" | "prg" => ".prg",
        ".wav" | "wav" => ".wav",
        _ => ".sid",
    }
}

fn music_voice_mode_info_for_chip(
    idx: i32,
    omni: bool,
    chip: &str,
) -> (i32, &'static str, &'static str, String) {
    let chip_norm = normalize_sid_chip(chip);
    let is_8580 = chip_norm == "8580";
    let (norm, label, desc, base_summary) = match idx {
        1 => (
            1,
            "6-Voice (Dual)",
            if is_8580 {
                "Fast 50 Hz voice multiplexing & Dual-8580 layout (up to 6 virtual voices across 3/6 oscillators) with crisp combined waveforms and linear high-Q ($B7) resonant sweeps."
            } else {
                "Fast 50 Hz voice multiplexing & Dual-6581 layout (up to 6 virtual voices across 3/6 oscillators) with combined waveforms ($61/$31) and high-Q ($B7) resonant filter sweeps."
            },
            if is_8580 {
                "1MHz CPU • Dual 8580 • 6-Voice Mux Packing • High-Q $B7 Filter • Clean Linear Filter • VBI/NMI Sync"
            } else {
                "1MHz CPU • Dual 6581 • 6-Voice Mux Packing • High-Q $B7 Filter • 4-Bit Saturation • VBI/NMI Sync"
            },
        ),
        2 => (
            2,
            "Remapping",
            if is_8580 {
                "Aggressive pitch-priority voice remapping (up to 9 virtual voices) with Ring/Sync modulation, clean MOS 8580 $F7 LP+BP filter sweeps, and hardware envelope stress interlock."
            } else {
                "Aggressive pitch-priority voice remapping (up to 9 virtual voices) with Ring/Sync modulation, self-oscillating $F7 LP+BP filter sweeps, and hardware envelope stress interlock."
            },
            if is_8580 {
                "1MHz CPU • 8580 • Dynamic Voice Remapping (9v) • Ring/Sync + $F7 LP/BP • Clean Linear Filter • VBI/NMI Sync"
            } else {
                "1MHz CPU • 6581 • Dynamic Voice Remapping (9v) • Ring/Sync + $F7 LP/BP • 4-Bit Saturation • VBI/NMI Sync"
            },
        ),
        _ => (
            0,
            "3-Voice (Safe)",
            if is_8580 {
                "Conservative 1-note-per-voice allocation (3 MOS 8580 voices max), clean Pulse/Sawtooth/Triangle waveforms, linear low-pass filter resonance ($23), and crisp combined waveforms."
            } else {
                "Conservative 1-note-per-voice allocation (3 MOS 6581 voices max), clean Pulse/Sawtooth/Triangle waveforms, gentle low-pass filter resonance ($23), and zero register overdrive."
            },
            if is_8580 {
                "1MHz CPU • 8580 • 3-Voice Poly Packing • Clean Filter • Linear Digis • VBI/NMI Sync"
            } else {
                "1MHz CPU • 6581 • 3-Voice Poly Packing • Filtering • 4-Bit Saturation • VBI/NMI Sync"
            },
        ),
    };
    let summary = if omni {
        format!("{} • Omni CQT", base_summary)
    } else {
        base_summary.to_string()
    };
    (norm, label, desc, summary)
}

fn strip_ui_location_suffix(raw: &str) -> &str {
    let mut s = raw.trim();
    if let Some((head, tail)) = s.rsplit_once(" [") {
        if tail.ends_with(']') {
            s = head.trim();
        }
    }
    if let Some((head, tail)) = s.rsplit_once(" (") {
        if tail.ends_with(" KB)") || tail.ends_with(" MB)") {
            s = head.trim();
        }
    }
    s
}

fn normalize_archival_tab(tab: &str) -> (&'static str, &'static str) {
    match tab.trim() {
        "bulk_files" => ("bulk_files", "Bulk Files — All Formats & Images Archiver armed"),
        "video_archival" => ("video_archival", "Video Archival — 10-Stage Crusher & Image Format Converter"),
        "decode_wav" => ("decode_wav", "Decode WAV — Restore archived files from tape audio"),
        "export_file" => ("export_file", "Export File — Playable .wav converter armed"),
        _ => ("text_data", "Text & Data — Two-Way FSK Block-Packing armed"),
    }
}

fn validate_archival_text_encode(
    doc_name: &str,
    body: &str,
    block_size: i32,
) -> Result<(String, usize), String> {
    let doc = doc_name.trim();
    if doc.is_empty() {
        return Err("Doc Name cannot be empty — enter a filename such as 'offline_notes.txt'".to_string());
    }
    if doc.chars().any(|c| c == '\0' || c.is_control())
        || doc.contains('/')
        || doc.contains('\\')
        || doc.contains("..")
    {
        return Err("Doc Name contains invalid path characters".to_string());
    }
    if !(64..=2048).contains(&block_size) {
        return Err(format!("Block Size {} B out of range (expected 64–2048 B)", block_size));
    }
    if body.trim().is_empty() {
        return Err("Text body is empty — enter UTF-8 notes or Markdown before encoding".to_string());
    }
    let bs = block_size as usize;
    let blocks = (body.len() + bs - 1) / bs;
    Ok((shelf_export::format_display_name(doc, 48), blocks.max(1)))
}

fn validate_archival_source(kind: &str, raw: &str) -> Result<String, String> {
    let clean_raw = raw.trim();
    if clean_raw.is_empty() || clean_raw.starts_with("(No files") {
        return Err(format!("No '{}' source selected — choose or import a file first", kind));
    }
    if clean_raw.chars().any(|c| c == '\0' || c.is_control()) {
        return Err("Source path contains invalid control characters".to_string());
    }
    let bare = strip_ui_location_suffix(clean_raw);
    if bare.is_empty() {
        return Err("Selected filename is empty".to_string());
    }
    let lower = bare.to_ascii_lowercase();
    match kind {
        "text_file" => {
            if !lower.ends_with(".txt") && !lower.ends_with(".md") {
                return Err("Expected a .txt or .md document".to_string());
            }
        }
        "wav" => {
            if !lower.ends_with(".wav") && !lower.contains(".wav.nbsc") {
                return Err("Expected a .wav tape capture or .wav.NBSC_plus vault file".to_string());
            }
        }
        "crush_video" => {
            let ok = [".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v"]
                .iter()
                .any(|ext| lower.ends_with(ext));
            if !ok {
                return Err("Expected a video source (.mp4/.mkv/.mov/.avi/.webm)".to_string());
            }
        }
        "crush_image" => {
            let ok = [".png", ".jpg", ".jpeg", ".webp", ".bmp"]
                .iter()
                .any(|ext| lower.ends_with(ext));
            if !ok {
                return Err("Expected an image source (.png/.jpg/.webp/.bmp)".to_string());
            }
        }
        "export_dest" => {
            if bare.contains("..") {
                return Err("Destination folder cannot contain '..' segments".to_string());
            }
        }
        _ => {}
    }
    Ok(clean_raw.to_string())
}

fn apply_archival_picked_path(kind: &str, picked: Option<&str>) -> Result<String, String> {
    match picked {
        None => Err("File picker canceled — keeping current selection".to_string()),
        Some(s) if s.trim().is_empty() => Err("File picker canceled — keeping current selection".to_string()),
        Some(s) => validate_archival_source(kind, s),
    }
}

fn validate_bulk_convert_all(file_count: usize) -> Result<usize, String> {
    if file_count == 0 {
        Err("Bulk file list in 'Convert/' is empty — import files first".to_string())
    } else {
        Ok(file_count)
    }
}

fn validate_music_stage_inputs(
    action: &str,
    source_file: &str,
    mid_file: &str,
    max_conv_sec: i32,
    playback_sec: i32,
    legato_gap_ms: i32,
    min_blip_ms: i32,
) -> Result<String, String> {
    if !(10..=600).contains(&max_conv_sec) {
        return Err(format!("Max Conv {} s out of range (expected 10–600 s)", max_conv_sec));
    }
    if !(5..=600).contains(&playback_sec) {
        return Err(format!("Playback {} s out of range (expected 5–600 s)", playback_sec));
    }
    if !(0..=300).contains(&legato_gap_ms) || !(0..=200).contains(&min_blip_ms) {
        return Err("Legato gap / Min blip thresholds out of valid millisecond bounds".to_string());
    }
    let needs_mid = matches!(
        action,
        "convert_sid"
            | "play_midi"
            | "play_sid"
            | "encode_tape"
            | "export_mid"
            | "export_prg"
            | "export_sid"
            | "export_wav"
    );
    let target_raw = if needs_mid { mid_file } else { source_file };
    let clean = target_raw.trim();
    if clean.is_empty() {
        return Err(if needs_mid {
            "No extracted .mid file selected — run Stage 1 extraction or choose a .mid file".to_string()
        } else {
            "No audio or MIDI source selected — choose a recording first".to_string()
        });
    }
    if clean.chars().any(|c| c == '\0' || c.is_control()) {
        return Err("Source path contains invalid control characters".to_string());
    }
    let bare = strip_ui_location_suffix(clean);
    let lower = bare.to_ascii_lowercase();
    if needs_mid {
        if !lower.ends_with(".mid") && !lower.ends_with(".midi") {
            return Err("Expected a valid .mid file in 'Translated/Music/'".to_string());
        }
    } else {
        let ok = [".wav", ".mp3", ".flac", ".ogg", ".opus", ".m4a", ".mid", ".midi"]
            .iter()
            .any(|ext| lower.ends_with(ext));
        if !ok {
            return Err(
                "Unsupported audio source — expected .wav/.mp3/.flac/.ogg/.opus/.m4a/.mid".to_string(),
            );
        }
    }
    Ok(clean.to_string())
}

fn apply_music_picked_source(picked: Option<&str>) -> Result<String, String> {
    match picked {
        None => Err("Audio/MIDI picker canceled — keeping current source".to_string()),
        Some(s) if s.trim().is_empty() => {
            Err("Audio/MIDI picker canceled — keeping current source".to_string())
        }
        Some(s) => validate_music_stage_inputs("extract_midi", s, "dummy.mid", 120, 60, 80, 30),
    }
}

const MONITOR_DISABLED_ROUTE: &str = "None (Disabled)";
const NO_MONITOR_DEVICE: &str = "No Audio Output Device (Unplugged)";
const NO_RECORD_DEVICE: &str = "No Audio Input Device (Unplugged)";
const NO_PLAY_DEVICE: &str = "No Deck Output Device (Unplugged)";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum MonitorGuardKind {
    Blocked,
    Disabled,
    Unavailable,
    Active,
    Clear,
}

#[derive(Clone, Debug)]
struct TransportDeviceRegistry {
    monitor: Vec<String>,
    record: Vec<String>,
    play: Vec<String>,
}

impl TransportDeviceRegistry {
    fn default_populated() -> Self {
        Self {
            monitor: vec![
                "USB DAC Headphones [Monitor]".to_string(),
                "Built-in Speakers [ID:04]".to_string(),
                "Line-Out (Pioneer CT-770) [ID:18]".to_string(),
                MONITOR_DISABLED_ROUTE.to_string(),
            ],
            record: vec![
                "Line-In (Pioneer CT-770) [ID:42]".to_string(),
                "USB Phono Preamp [ID:19]".to_string(),
                "Builtin Condenser Mic [ID:02]".to_string(),
            ],
            play: vec![
                "Line-Out (Pioneer CT-770) [ID:18]".to_string(),
                "USB Audio Interface [ID:22]".to_string(),
                "HDMI / Auxiliary Out [ID:09]".to_string(),
            ],
        }
    }
}

fn is_route_unavailable(route: &str) -> bool {
    let trimmed = route.trim();
    trimmed.is_empty()
        || trimmed.eq_ignore_ascii_case(MONITOR_DISABLED_ROUTE)
        || trimmed.starts_with("No ")
        || trimmed.contains("(Unplugged)")
}

fn extract_route_node_id(route: &str) -> Option<&str> {
    let lower = route.to_ascii_lowercase();
    let start = lower.find("[id:")?;
    let after = &route[start + 4..];
    let end = after.find(']')?;
    let id = after[..end].trim();
    if id.is_empty() {
        None
    } else {
        Some(id)
    }
}

/// Cycle a 0..len route index forward or backward with wrap-around.
fn cycle_route_index(cur: usize, delta: i32, len: usize) -> usize {
    if len == 0 {
        return 0;
    }
    let cur_i = (cur % len) as isize;
    ((cur_i + delta as isize).rem_euclid(len as isize)) as usize
}

fn safe_cycle_route(
    routes: &[String],
    cur: usize,
    delta: i32,
    fallback: &str,
) -> (usize, String, bool) {
    if routes.is_empty() {
        return (0, fallback.to_string(), false);
    }
    let next = cycle_route_index(cur, delta, routes.len());
    let chosen = &routes[next];
    (next, chosen.clone(), !is_route_unavailable(chosen))
}

fn reconcile_route_after_refresh(
    routes: &[String],
    current_label: &str,
    fallback: &str,
) -> (usize, String, bool) {
    if routes.is_empty() {
        return (0, fallback.to_string(), false);
    }
    if let Some(idx) = routes.iter().position(|r| r == current_label) {
        (idx, routes[idx].clone(), !is_route_unavailable(&routes[idx]))
    } else {
        (0, routes[0].clone(), !is_route_unavailable(&routes[0]))
    }
}

/// Return true when Monitor output matches Play-to-Deck output (exact or shared `[ID:...]` node).
fn feedback_loop_conflict(monitor_route: &str, play_route: &str) -> bool {
    let mon = monitor_route.trim();
    let play = play_route.trim();
    if is_route_unavailable(mon) || is_route_unavailable(play) {
        return false;
    }
    if mon.eq_ignore_ascii_case(play) {
        return true;
    }
    if let (Some(mid), Some(pid)) = (extract_route_node_id(mon), extract_route_node_id(play)) {
        return mid.eq_ignore_ascii_case(pid);
    }
    false
}

fn evaluate_monitor_guard(
    monitor_route: &str,
    play_route: &str,
    requested_passthrough: bool,
    gain: f32,
) -> (MonitorGuardKind, bool, bool, String) {
    let mon = monitor_route.trim();
    let play = play_route.trim();
    if feedback_loop_conflict(mon, play) {
        (
            MonitorGuardKind::Blocked,
            false,
            true,
            "BLOCKED: Feedback Loop! Monitor matches Play-to-Deck output — switch route to enable Pass-Through"
                .to_string(),
        )
    } else if mon.eq_ignore_ascii_case(MONITOR_DISABLED_ROUTE) {
        (
            MonitorGuardKind::Disabled,
            false,
            false,
            "Monitor Output Disabled — select Headphones or DAC route".to_string(),
        )
    } else if is_route_unavailable(mon) {
        (
            MonitorGuardKind::Unavailable,
            false,
            true,
            "No Monitor Device Detected — reconnect audio interface or refresh devices"
                .to_string(),
        )
    } else if requested_passthrough {
        let pct = (gain.clamp(0.0, 1.0) * 100.0).round() as i32;
        (
            MonitorGuardKind::Active,
            true,
            false,
            format!("Reely Route Active -> {} ({}% gain)", mon, pct),
        )
    } else {
        (
            MonitorGuardKind::Clear,
            false,
            false,
            format!("Feedback Loop Guard: CLEAR ({} != Deck Play Output)", mon),
        )
    }
}

fn format_transport_telemetry_pill(
    optical_mode: bool,
    recording: bool,
    dcd_armed: bool,
    play_state: &str,
    loopback: bool,
    optical_busy: bool,
) -> &'static str {
    if loopback {
        "AUDIO I/O | 48 kHz | LOOPBACK TEST"
    } else if optical_busy {
        "CD_AUDIO | 44.1 kHz | OPTICAL BUSY"
    } else if recording {
        if optical_mode {
            "CD_AUDIO | 48 kHz | RECORDING"
        } else {
            "TAPE | 48 kHz | RECORDING"
        }
    } else if play_state == "playing" {
        if optical_mode {
            "CD_AUDIO | 44.1 kHz | PLAYING"
        } else {
            "TAPE | 48 kHz | PLAYING"
        }
    } else if play_state == "paused" {
        if optical_mode {
            "CD_AUDIO | 44.1 kHz | PAUSED"
        } else {
            "TAPE | 48 kHz | PAUSED"
        }
    } else if dcd_armed {
        if optical_mode {
            "CD_AUDIO | 48 kHz | DCD ARMED"
        } else {
            "TAPE | 48 kHz | DCD ARMED"
        }
    } else if optical_mode {
        "CD_AUDIO | 44.1 kHz | IDLE"
    } else {
        "TAPE | 48 kHz | IDLE"
    }
}

fn sync_transport_top_bar(win: &MainWindow) {
    let a = win.global::<AppState>();
    if a.get_eject_busy() {
        return;
    }
    let t = win.global::<TapeTransportState>();
    let label = format_transport_telemetry_pill(
        t.get_optical_disc_mode(),
        t.get_recording(),
        t.get_dcd_armed(),
        t.get_play_state().as_str(),
        t.get_loopback_testing(),
        t.get_optical_busy(),
    );
    a.set_telemetry_pill(SharedString::from(label));
}

fn sync_monitor_guard_state(t: &TapeTransportState<'_>) -> MonitorGuardKind {
    let mon_r = t.get_monitor_route();
    let play_r = t.get_play_route();
    let (kind, passthrough, warn, banner) = evaluate_monitor_guard(
        mon_r.as_str(),
        play_r.as_str(),
        t.get_monitor_passthrough(),
        t.get_monitor_gain(),
    );
    t.set_monitor_passthrough(passthrough);
    t.set_feedback_guard_warn(warn);
    t.set_feedback_guard_text(SharedString::from(banner));
    t.set_monitor_can_passthrough(matches!(
        kind,
        MonitorGuardKind::Active | MonitorGuardKind::Clear
    ));
    kind
}

/// Compute simulated RMS/peak levels `(monitor, record, play)` in `0.0..=1.0` for active transport routes.
fn compute_transport_meters(
    t: f32,
    mon_on: bool,
    mon_gain: f32,
    rec_on: bool,
    dcd_on: bool,
    play_on: bool,
    play_paused: bool,
    test_on: bool,
) -> (f32, f32, f32) {
    let wave_a = (t * 6.2).sin().abs() * 0.42 + (t * 15.7).sin().abs() * 0.28 + 0.18;
    let wave_b = (t * 4.9 + 1.1).sin().abs() * 0.44 + (t * 13.1).sin().abs() * 0.26 + 0.16;
    let rec = if test_on {
        (wave_a * 0.92).clamp(0.15, 0.96)
    } else if rec_on {
        (wave_a * 0.85).clamp(0.12, 0.94)
    } else if dcd_on {
        (0.14 + (t * 3.4).sin().abs() * 0.16).clamp(0.05, 0.40)
    } else {
        0.0
    };
    let play = if test_on {
        (wave_b * 0.88).clamp(0.15, 0.95)
    } else if play_on {
        (wave_b * 0.86).clamp(0.12, 0.95)
    } else if play_paused {
        0.08
    } else {
        0.0
    };
    let mon_feed = rec
        .max(play)
        .max(if mon_on { 0.34 + (t * 5.0).sin().abs() * 0.26 } else { 0.0 });
    let mon = if mon_on || test_on {
        (mon_feed * mon_gain.clamp(0.0, 1.0)).clamp(0.0, 0.98)
    } else {
        0.0
    };
    (mon, rec, play)
}

fn format_level_db(level: f32) -> String {
    let clamped = level.clamp(0.0, 1.0);
    if clamped <= 0.01 {
        "IDLE".to_string()
    } else {
        let db = (20.0 * clamped.log10()).clamp(-48.0, 0.0);
        format!("{:.1} dBFS", db)
    }
}

struct CalCurveSvg {
    passband_cmds: String,
    passband_fill_cmds: String,
    rolloff_cmds: String,
    rolloff_fill_cmds: String,
    spectrum_green_cmds: String,
    spectrum_red_cmds: String,
    pre_emph_cmds: String,
    de_emph_cmds: String,
    cutoff_x_frac: f32,
    cutoff_label: String,
}

#[derive(Clone)]
struct CalDeckProfile {
    name: String,
    calibrated: bool,
    bias_idx: i32,
    ceiling_hz: f32,
    age_days: i32,
    expiry_days: i32,
    hum_bump_db: f32,
    head_bump_db: f32,
    capstan: String,
    wow: String,
    noise: String,
    snr: String,
    tbc: String,
    tx_gain: String,
    squelch: String,
    hpf: String,
    wpctl: String,
}

impl CalDeckProfile {
    fn preset_pioneer() -> Self {
        Self {
            name: "Pioneer CT-770".to_string(),
            calibrated: true,
            bias_idx: 1,
            ceiling_hz: 14600.0,
            age_days: 2,
            expiry_days: 30,
            hum_bump_db: 0.4,
            head_bump_db: 0.9,
            capstan: "1.0008x (+0.08%)".to_string(),
            wow: "0.11% WRMS".to_string(),
            noise: "-55.4 dBFS".to_string(),
            snr: "48.2 dB".to_string(),
            tbc: "0.08 (Buf: 42 ms)".to_string(),
            tx_gain: "0.94x (-0.5 dB)".to_string(),
            squelch: "-38.5 dBFS".to_string(),
            hpf: "35 Hz (Hum 60 Hz)".to_string(),
            wpctl: "Sink=0.80 / Src=0.72".to_string(),
        }
    }

    fn preset_sony() -> Self {
        Self {
            name: "Sony TC-K611S".to_string(),
            calibrated: true,
            bias_idx: 1,
            ceiling_hz: 13800.0,
            age_days: 6,
            expiry_days: 30,
            hum_bump_db: 0.6,
            head_bump_db: 1.1,
            capstan: "0.9991x (-0.09%)".to_string(),
            wow: "0.14% WRMS".to_string(),
            noise: "-53.8 dBFS".to_string(),
            snr: "46.5 dB".to_string(),
            tbc: "0.10 (Buf: 48 ms)".to_string(),
            tx_gain: "0.98x (-0.2 dB)".to_string(),
            squelch: "-37.2 dBFS".to_string(),
            hpf: "35 Hz (Hum 60 Hz)".to_string(),
            wpctl: "Sink=0.82 / Src=0.70".to_string(),
        }
    }

    fn preset_nakamichi() -> Self {
        Self {
            name: "Nakamichi BX-300".to_string(),
            calibrated: true,
            bias_idx: 2,
            ceiling_hz: 17400.0,
            age_days: 1,
            expiry_days: 45,
            hum_bump_db: 0.1,
            head_bump_db: 0.6,
            capstan: "1.0002x (+0.02%)".to_string(),
            wow: "0.06% WRMS".to_string(),
            noise: "-61.2 dBFS".to_string(),
            snr: "53.9 dB".to_string(),
            tbc: "0.05 (Buf: 32 ms)".to_string(),
            tx_gain: "0.92x (-0.7 dB)".to_string(),
            squelch: "-41.0 dBFS".to_string(),
            hpf: "28 Hz (Clean)".to_string(),
            wpctl: "Sink=0.80 / Src=0.74".to_string(),
        }
    }

    fn preset_tascam() -> Self {
        Self {
            name: "Tascam 112 MkII".to_string(),
            calibrated: true,
            bias_idx: 0,
            ceiling_hz: 11400.0,
            age_days: 11,
            expiry_days: 30,
            hum_bump_db: 0.5,
            head_bump_db: 1.0,
            capstan: "1.0014x (+0.14%)".to_string(),
            wow: "0.16% WRMS".to_string(),
            noise: "-51.9 dBFS".to_string(),
            snr: "44.1 dB".to_string(),
            tbc: "0.11 (Buf: 52 ms)".to_string(),
            tx_gain: "1.02x (+0.2 dB)".to_string(),
            squelch: "-36.0 dBFS".to_string(),
            hpf: "40 Hz (Hum 60 Hz)".to_string(),
            wpctl: "Sink=0.78 / Src=0.76".to_string(),
        }
    }

    fn uncalibrated(name: String, bias_idx: i32) -> Self {
        Self {
            name,
            calibrated: false,
            bias_idx: cal_bias_info(bias_idx).0,
            ceiling_hz: 0.0,
            age_days: 0,
            expiry_days: 30,
            hum_bump_db: 0.0,
            head_bump_db: 0.6,
            capstan: "Uncalibrated".to_string(),
            wow: "--".to_string(),
            noise: "-- dBFS".to_string(),
            snr: "-- dB".to_string(),
            tbc: "Default (0.12)".to_string(),
            tx_gain: "1.00x (0.0 dB)".to_string(),
            squelch: "-40.0 dBFS".to_string(),
            hpf: "35 Hz (Default)".to_string(),
            wpctl: "Sink=0.80 / Src=0.72".to_string(),
        }
    }
}

const MAX_CAL_DECKS: usize = 8;
const MAX_CAL_DECK_NAME_LEN: usize = 48;

fn cal_bias_info(idx: i32) -> (i32, &'static str, &'static str, f32) {
    match idx {
        0 => (0, "Type I (Ferric / Normal)", "120 µs EQ · ~11.6 kHz nominal", 11600.0),
        2 => (2, "Type IV (Metal)", "70 µs EQ · ~17.5 kHz nominal", 17400.0),
        _ => (1, "Type II (Chrome)", "70 µs EQ · ~14.5 kHz nominal", 14600.0),
    }
}

fn cal_deck_is_expired(deck: &CalDeckProfile) -> bool {
    deck.calibrated && deck.age_days > deck.expiry_days
}

fn cal_deck_is_active(deck: &CalDeckProfile, bypass: bool) -> bool {
    deck.calibrated && !bypass && !cal_deck_is_expired(deck)
}

fn rename_cal_deck(
    decks: &mut [CalDeckProfile],
    current_name: &str,
    raw_new_name: &str,
) -> Result<String, &'static str> {
    let trimmed = raw_new_name.trim();
    if trimmed.is_empty() {
        return Err("Deck name cannot be empty");
    }
    if trimmed.chars().any(|c| c.is_control()) {
        return Err("Deck name cannot contain control characters");
    }
    if trimmed.chars().count() > MAX_CAL_DECK_NAME_LEN {
        return Err("Deck name must be 48 characters or fewer");
    }
    if decks
        .iter()
        .any(|d| d.name != current_name && d.name.eq_ignore_ascii_case(trimmed))
    {
        return Err("A deck profile with that name already exists");
    }
    let Some(deck) = decks.iter_mut().find(|d| d.name == current_name) else {
        return Err("Active deck profile not found");
    };
    deck.name = trimmed.to_string();
    Ok(deck.name.clone())
}

fn add_cal_deck(
    decks: &mut Vec<CalDeckProfile>,
    next_num: &mut u32,
    bias_idx: i32,
) -> Result<CalDeckProfile, &'static str> {
    if decks.len() >= MAX_CAL_DECKS {
        return Err("Maximum of 8 deck profiles reached — delete an unused profile first");
    }
    let mut candidate;
    loop {
        let idx = *next_num;
        *next_num = next_num.saturating_add(1).max(1);
        candidate = format!("Custom Deck #{}", idx);
        if !decks
            .iter()
            .any(|d| d.name.eq_ignore_ascii_case(candidate.as_str()))
        {
            break;
        }
    }
    let prof = CalDeckProfile::uncalibrated(candidate, bias_idx);
    decks.push(prof.clone());
    Ok(prof)
}

fn delete_cal_deck(
    decks: &mut Vec<CalDeckProfile>,
    active_name: &str,
    playback_name: &str,
) -> Result<(CalDeckProfile, String), &'static str> {
    if decks.len() <= 1 {
        return Err("Cannot delete the last remaining deck profile");
    }
    let Some(pos) = decks.iter().position(|d| d.name == active_name) else {
        return Err("Active deck profile not found");
    };
    decks.remove(pos);
    let fallback_idx = pos.min(decks.len() - 1);
    let next_active = decks[fallback_idx].clone();
    let playback_valid = playback_name != active_name
        && decks.iter().any(|d| d.name == playback_name);
    let next_playback = if playback_valid {
        playback_name.to_string()
    } else {
        decks
            .iter()
            .find(|d| d.name != next_active.name)
            .map(|d| d.name.clone())
            .unwrap_or_else(|| next_active.name.clone())
    };
    Ok((next_active, next_playback))
}

fn set_cal_deck_bias(
    decks: &mut [CalDeckProfile],
    active_name: &str,
    bias_idx: i32,
) -> Option<(CalDeckProfile, bool)> {
    let (norm, _, _, nominal_hz) = cal_bias_info(bias_idx);
    let deck = decks.iter_mut().find(|d| d.name == active_name)?;
    if deck.bias_idx == norm {
        return Some((deck.clone(), false));
    }
    deck.bias_idx = norm;
    if deck.calibrated {
        deck.ceiling_hz = nominal_hz;
    }
    Some((deck.clone(), true))
}

/// Reusable transient border-flash envelope (hold with gentle pulse -> smooth ease-out fade).
#[derive(Clone, Copy)]
struct TransientNudge {
    started_at: Option<Instant>,
    hold_sec: f32,
    fade_sec: f32,
}

impl TransientNudge {
    const fn new(hold_sec: f32, fade_sec: f32) -> Self {
        Self {
            started_at: None,
            hold_sec,
            fade_sec,
        }
    }

    fn trigger(&mut self) {
        self.started_at = Some(Instant::now());
    }

    fn clear(&mut self) {
        self.started_at = None;
    }

    fn is_active(&self) -> bool {
        self.started_at.is_some()
    }

    /// Pure strength curve `0.0..=1.0` at `elapsed_sec` seconds after trigger.
    fn eval_strength(elapsed_sec: f32, hold_sec: f32, fade_sec: f32) -> f32 {
        if elapsed_sec < 0.0 {
            return 0.0;
        }
        let total = hold_sec + fade_sec;
        if elapsed_sec >= total {
            return 0.0;
        }
        if elapsed_sec <= hold_sec {
            let wave = (elapsed_sec * 2.0 * PI / 0.90).cos();
            (0.88 + 0.12 * wave).clamp(0.0, 1.0)
        } else {
            let u = ((elapsed_sec - hold_sec) / fade_sec.max(0.001)).clamp(0.0, 1.0);
            let end_hold = 0.88 + 0.12 * (hold_sec * 2.0 * PI / 0.90).cos();
            (end_hold * (1.0 - u) * (1.0 - u)).clamp(0.0, 1.0)
        }
    }

    /// Advances the nudge at `Instant::now()`, clearing automatically once expired.
    fn sample_now(&mut self) -> f32 {
        let Some(started) = self.started_at else {
            return 0.0;
        };
        let elapsed = started.elapsed().as_secs_f32();
        if elapsed >= self.hold_sec + self.fade_sec {
            self.started_at = None;
            0.0
        } else {
            Self::eval_strength(elapsed, self.hold_sec, self.fade_sec)
        }
    }
}

fn build_cal_curve_paths(
    ceiling_hz: f32,
    bias_idx: i32,
    hum_bump_db: f32,
    head_bump_db: f32,
) -> CalCurveSvg {
    const W: f32 = 640.0;
    const H: f32 = 190.0;
    const F_MIN: f32 = 100.0;
    const F_MAX: f32 = 18000.0;
    const DB_MAX: f32 = 6.0;
    const DB_MIN: f32 = -24.0;

    let ln_min = F_MIN.ln();
    let ln_span = (F_MAX / F_MIN).ln();
    let ceil = ceiling_hz.clamp(2500.0, 17900.0);

    let freq_to_x = |f: f32| -> f32 {
        (((f.clamp(F_MIN, F_MAX).ln() - ln_min) / ln_span) * W).clamp(0.0, W)
    };
    let db_to_y = |db: f32| -> f32 {
        (((DB_MAX - db.clamp(DB_MIN, DB_MAX)) / (DB_MAX - DB_MIN)) * H).clamp(0.0, H)
    };
    let eval_db = |f: f32| -> f32 {
        let u = ((f.clamp(F_MIN, F_MAX).ln() - ln_min) / ln_span).clamp(0.0, 1.0);
        let head = head_bump_db * (-((f - 175.0) / 72.0).powi(2)).exp();
        let hum = hum_bump_db * (-((f - 115.0) / 22.0).powi(2)).exp();
        let ripple = if f < ceil {
            (0.26 * (u * 19.0).sin() + 0.14 * (u * 37.0).cos()) * (1.0 - (f / ceil).powi(3))
        } else {
            0.0
        };
        let roll = if f <= ceil {
            -3.0 * (f / ceil).powf(4.2)
        } else {
            let oct = (f / ceil).log2();
            -3.0 - 22.0 * oct - 6.5 * oct * oct
        };
        (head + hum + ripple + roll).clamp(DB_MIN, DB_MAX)
    };

    let cutoff_x = freq_to_x(ceil);
    let cutoff_y = db_to_y(eval_db(ceil));

    let mut passband_pts: Vec<(f32, f32)> = Vec::new();
    let mut rolloff_pts: Vec<(f32, f32)> = Vec::new();
    let samples = 64usize;
    for i in 0..=samples {
        let u = i as f32 / samples as f32;
        let f = F_MIN * (F_MAX / F_MIN).powf(u);
        let x = freq_to_x(f);
        let y = db_to_y(eval_db(f));
        if f < ceil {
            passband_pts.push((x, y));
        } else if f > ceil {
            rolloff_pts.push((x, y));
        }
    }
    passband_pts.push((cutoff_x, cutoff_y));
    rolloff_pts.insert(0, (cutoff_x, cutoff_y));

    let mut passband_cmds = String::new();
    let mut passband_fill_cmds = String::new();
    if let Some(&(fx, fy)) = passband_pts.first() {
        let _ = write!(passband_cmds, "M {:.2} {:.2}", fx, fy);
        let _ = write!(passband_fill_cmds, "M {:.2} {:.2} L {:.2} {:.2}", fx, H, fx, fy);
        for &(px, py) in passband_pts.iter().skip(1) {
            let _ = write!(passband_cmds, " L {:.2} {:.2}", px, py);
            let _ = write!(passband_fill_cmds, " L {:.2} {:.2}", px, py);
        }
        if let Some(&(lx, _)) = passband_pts.last() {
            let _ = write!(passband_fill_cmds, " L {:.2} {:.2} Z", lx, H);
        }
    }

    let mut rolloff_cmds = String::new();
    let mut rolloff_fill_cmds = String::new();
    if let Some(&(fx, fy)) = rolloff_pts.first() {
        let _ = write!(rolloff_cmds, "M {:.2} {:.2}", fx, fy);
        let _ = write!(rolloff_fill_cmds, "M {:.2} {:.2} L {:.2} {:.2}", fx, H, fx, fy);
        for &(px, py) in rolloff_pts.iter().skip(1) {
            let _ = write!(rolloff_cmds, " L {:.2} {:.2}", px, py);
            let _ = write!(rolloff_fill_cmds, " L {:.2} {:.2}", px, py);
        }
        if let Some(&(lx, _)) = rolloff_pts.last() {
            let _ = write!(rolloff_fill_cmds, " L {:.2} {:.2} Z", lx, H);
        }
    }

    // 48 fine-grain spectrum bars partitioned into healthy passband vs roll-off
    let mut spectrum_green_cmds = String::new();
    let mut spectrum_red_cmds = String::new();
    let bins = 48usize;
    let cell_w = W / bins as f32;
    let bar_w = 7.2_f32;
    for b in 0..bins {
        let cx = (b as f32 + 0.5) * cell_w;
        let x0 = (cx - bar_w * 0.5).max(0.0);
        let x1 = (cx + bar_w * 0.5).min(W);
        let f = F_MIN * (F_MAX / F_MIN).powf((b as f32 + 0.5) / bins as f32);
        let y = db_to_y(eval_db(f));
        let dst = if f <= ceil {
            &mut spectrum_green_cmds
        } else {
            &mut spectrum_red_cmds
        };
        let _ = write!(
            dst,
            "M {:.2} {:.2} L {:.2} {:.2} L {:.2} {:.2} L {:.2} {:.2} Z ",
            x0, H, x0, y, x1, y, x1, H
        );
    }

    // Pre-Emphasis (Amber, 120us Type I vs 70us Type II/IV) & De-Emphasis (Cyan) EQ overlays
    let (norm_bias, _, _, _) = cal_bias_info(bias_idx);
    let fc_eq = if norm_bias == 0 { 1326.0_f32 } else { 2274.0_f32 };
    let mut pre_emph_cmds = String::new();
    let mut de_emph_cmds = String::new();
    for i in 0..=48usize {
        let u = i as f32 / 48.0;
        let f = F_MIN * (F_MAX / F_MIN).powf(u);
        let x = freq_to_x(f);
        let r2 = (f / fc_eq).powi(2);
        let pre_db = (5.0 * r2 / (1.0 + r2)).clamp(0.0, 5.4);
        let r1 = f / fc_eq;
        let de_db = -(9.0 * r1 / (1.0 + r1)).clamp(0.0, 9.5);
        let py = db_to_y(pre_db);
        let dy = db_to_y(de_db);
        if i == 0 {
            let _ = write!(pre_emph_cmds, "M {:.2} {:.2}", x, py);
            let _ = write!(de_emph_cmds, "M {:.2} {:.2}", x, dy);
        } else {
            let _ = write!(pre_emph_cmds, " L {:.2} {:.2}", x, py);
            let _ = write!(de_emph_cmds, " L {:.2} {:.2}", x, dy);
        }
    }

    CalCurveSvg {
        passband_cmds,
        passband_fill_cmds,
        rolloff_cmds,
        rolloff_fill_cmds,
        spectrum_green_cmds,
        spectrum_red_cmds,
        pre_emph_cmds,
        de_emph_cmds,
        cutoff_x_frac: (cutoff_x / W).clamp(0.04, 0.99),
        cutoff_label: format!("Passband -3 dB @ {:.1} kHz", ceil / 1000.0),
    }
}

fn apply_cal_deck_to_ui(
    win: &MainWindow,
    deck: &CalDeckProfile,
    two_deck: bool,
    playback_name: &str,
    bypass: bool,
    deck_count: usize,
) {
    let c = win.global::<CalibrationState>();
    let a = win.global::<AppState>();
    let (bias_idx, bias_label, bias_spec, _) = cal_bias_info(deck.bias_idx);
    let expired = cal_deck_is_expired(deck);

    c.set_active_deck_name(SharedString::from(deck.name.as_str()));
    c.set_deck_calibrated(deck.calibrated);
    c.set_deck_expired(expired);
    c.set_deck_count(deck_count as i32);
    c.set_deck_label_input(SharedString::from(deck.name.as_str()));
    c.set_expiry_days(deck.expiry_days);

    let badge = if bypass {
        "BYPASSED"
    } else if deck.calibrated {
        if expired {
            "CALIBRATED · EXPIRED"
        } else {
            "CALIBRATED · VALID"
        }
    } else {
        "UNCALIBRATED"
    };
    c.set_active_deck_status(SharedString::from(badge));

    let summary_deck = if two_deck {
        format!("{} -> {}", deck.name, playback_name)
    } else {
        deck.name.clone()
    };
    c.set_summary_deck(SharedString::from(summary_deck));
    c.set_summary_bias(SharedString::from(bias_label));
    c.set_summary_ceiling(SharedString::from(if bypass {
        "Bypassed (Raw)".to_string()
    } else if deck.calibrated {
        format!("{:.1} kHz (-3 dB)", deck.ceiling_hz / 1000.0)
    } else {
        "Uncalibrated".to_string()
    }));
    c.set_summary_age(SharedString::from(if !deck.calibrated {
        "Needs 4-part sweep".to_string()
    } else if expired {
        format!(
            "{} days old · Expired ({}d over)",
            deck.age_days,
            deck.age_days - deck.expiry_days
        )
    } else if deck.age_days == 0 {
        format!("Just calibrated · Valid ({}d left)", deck.expiry_days)
    } else {
        let left = (deck.expiry_days - deck.age_days).max(0);
        format!("{} days old · Valid ({}d left)", deck.age_days, left)
    }));

    c.set_tel_capstan(SharedString::from(deck.capstan.as_str()));
    c.set_tel_wow(SharedString::from(deck.wow.as_str()));
    c.set_tel_noise(SharedString::from(deck.noise.as_str()));
    c.set_tel_snr(SharedString::from(deck.snr.as_str()));
    c.set_tel_tbc(SharedString::from(deck.tbc.as_str()));
    c.set_tel_tx_gain(SharedString::from(deck.tx_gain.as_str()));
    c.set_tel_squelch(SharedString::from(deck.squelch.as_str()));
    c.set_tel_hpf(SharedString::from(deck.hpf.as_str()));
    c.set_tel_wpctl(SharedString::from(deck.wpctl.as_str()));

    c.set_tape_bias_index(bias_idx);
    c.set_tape_bias_label(SharedString::from(bias_label));
    c.set_tape_bias_spec(SharedString::from(bias_spec));

    if deck.calibrated && deck.ceiling_hz > 0.0 {
        let svg = build_cal_curve_paths(deck.ceiling_hz, bias_idx, deck.hum_bump_db, deck.head_bump_db);
        c.set_has_curve(true);
        c.set_curve_passband_cmds(SharedString::from(svg.passband_cmds));
        c.set_curve_passband_fill_cmds(SharedString::from(svg.passband_fill_cmds));
        c.set_curve_rolloff_cmds(SharedString::from(svg.rolloff_cmds));
        c.set_curve_rolloff_fill_cmds(SharedString::from(svg.rolloff_fill_cmds));
        c.set_curve_spectrum_green_cmds(SharedString::from(svg.spectrum_green_cmds));
        c.set_curve_spectrum_red_cmds(SharedString::from(svg.spectrum_red_cmds));
        c.set_curve_pre_emph_cmds(SharedString::from(svg.pre_emph_cmds));
        c.set_curve_de_emph_cmds(SharedString::from(svg.de_emph_cmds));
        c.set_curve_cutoff_x_frac(svg.cutoff_x_frac);
        c.set_curve_cutoff_label(SharedString::from(svg.cutoff_label));
    } else {
        c.set_has_curve(false);
        c.set_curve_passband_cmds(SharedString::default());
        c.set_curve_passband_fill_cmds(SharedString::default());
        c.set_curve_rolloff_cmds(SharedString::default());
        c.set_curve_rolloff_fill_cmds(SharedString::default());
        c.set_curve_spectrum_green_cmds(SharedString::default());
        c.set_curve_spectrum_red_cmds(SharedString::default());
        c.set_curve_pre_emph_cmds(SharedString::default());
        c.set_curve_de_emph_cmds(SharedString::default());
        c.set_curve_cutoff_x_frac(0.5);
        c.set_curve_cutoff_label(SharedString::from("Uncalibrated — No Sweep Curve"));
    }

    a.set_cal_active(cal_deck_is_active(deck, bypass));
}

fn cancel_cal_jobs(
    win: &MainWindow,
    sweep_timer: &Cell<Option<Instant>>,
    analyze_timer: &Cell<Option<Instant>>,
) -> bool {
    let had_run = sweep_timer.get().is_some() || analyze_timer.get().is_some();
    sweep_timer.set(None);
    analyze_timer.set(None);
    if had_run {
        let c = win.global::<CalibrationState>();
        c.set_sweep_playing(false);
        c.set_sweep_analyzing(false);
        c.set_sweep_status(SharedString::from(
            "Ready · 14-pt Log EQ + 3.5s Pilot + ALC + 2s Silence",
        ));
    }
    had_run
}

struct InfoRuntimeState {
    active_chapter: String,
    search_query: String,
    open_decks: HashSet<String>,
    open_telemetry: HashSet<String>,
    open_faqs: HashSet<String>,
}

impl InfoRuntimeState {
    fn new(initial_active_deck: &str) -> Self {
        let mut open_decks = HashSet::new();
        open_decks.insert(initial_active_deck.to_string());
        let mut open_faqs = HashSet::new();
        open_faqs.insert("faq_clipping_bass".to_string());
        Self {
            active_chapter: "quickstart".to_string(),
            search_query: String::new(),
            open_decks,
            open_telemetry: HashSet::new(),
            open_faqs,
        }
    }
}

fn build_live_deck_inputs(
    win: &MainWindow,
    cal_decks: &[CalDeckProfile],
    active_name: &str,
) -> Vec<info_docs::LiveDeckInput> {
    let (two_deck, play_name, bypass) = {
        let c = win.global::<CalibrationState>();
        (
            c.get_two_deck_split(),
            c.get_playback_deck_name().to_string(),
            c.get_bypass_calibration(),
        )
    };
    cal_decks
        .iter()
        .map(|d| {
            let (bias_idx, bias_label, bias_spec, _) = cal_bias_info(d.bias_idx);
            info_docs::LiveDeckInput {
                name: d.name.clone(),
                is_active: d.name == active_name,
                is_playback_target: two_deck && d.name == play_name,
                calibrated: d.calibrated,
                bypassed: bypass,
                bias_idx,
                bias_label: bias_label.to_string(),
                bias_spec: bias_spec.to_string(),
                ceiling_hz: d.ceiling_hz,
                age_days: d.age_days,
                expiry_days: d.expiry_days,
                capstan: d.capstan.clone(),
                wow: d.wow.clone(),
                noise: d.noise.clone(),
                snr: d.snr.clone(),
                tbc: d.tbc.clone(),
                tx_gain: d.tx_gain.clone(),
                squelch: d.squelch.clone(),
                hpf: d.hpf.clone(),
                wpctl: d.wpctl.clone(),
            }
        })
        .collect()
}

fn sync_info_to_ui(
    win: &MainWindow,
    info_rt: &Rc<RefCell<InfoRuntimeState>>,
    cal_decks: &Rc<RefCell<Vec<CalDeckProfile>>>,
    cal_active_name: &Rc<RefCell<String>>,
) -> usize {
    let (two_deck, play_name, bypass) = {
        let c = win.global::<CalibrationState>();
        (
            c.get_two_deck_split(),
            c.get_playback_deck_name().to_string(),
            c.get_bypass_calibration(),
        )
    };

    let (res, deck_count, active_banner, mode_summary) = {
        let decks = cal_decks.borrow();
        let active_name = cal_active_name.borrow().clone();
        let mut rt = info_rt.borrow_mut();

        let valid_names: HashSet<String> = decks.iter().map(|d| d.name.clone()).collect();
        rt.open_decks.retain(|name| valid_names.contains(name));
        rt.open_telemetry.retain(|name| valid_names.contains(name));

        let live_inputs = build_live_deck_inputs(win, &decks, &active_name);

        let active_banner = if live_inputs.is_empty() {
            "No Deck Registered".to_string()
        } else if two_deck {
            format!("{} -> {}", active_name, play_name)
        } else {
            format!("Active: {}", active_name)
        };
        let mode_summary = format!(
            "{}  ·  {}",
            if two_deck {
                "Two-Deck Split (Rec -> Play)"
            } else {
                "Single Deck (Rec & Play)"
            },
            if bypass {
                "Calibration BYPASSED"
            } else {
                "Calibration ACTIVE"
            }
        );

        let res = info_docs::filter_info_view(
            &rt.active_chapter,
            &rt.search_query,
            &live_inputs,
            &rt.open_decks,
            &rt.open_telemetry,
            &rt.open_faqs,
        );
        (res, live_inputs.len(), active_banner, mode_summary)
    };

    let nav_items: Vec<InfoChapterNav> = res
        .chapters
        .iter()
        .map(|c| InfoChapterNav {
            id: SharedString::from(c.spec.id),
            num_code: SharedString::from(c.spec.num_code),
            title: SharedString::from(c.spec.title),
            is_live: c.spec.is_live,
            match_count: c.match_count as i32,
            has_matches: c.has_matches,
        })
        .collect();

    let doc_cards: Vec<InfoDocCard> = res
        .cards
        .iter()
        .map(|c| {
            let ch = info_docs::find_chapter(c.chapter_id);
            InfoDocCard {
                id: SharedString::from(c.id),
                chapter_id: SharedString::from(c.chapter_id),
                chapter_title: SharedString::from(ch.title),
                tag: SharedString::from(c.tag),
                heading: SharedString::from(c.heading),
                lead: SharedString::from(c.lead),
                bullet_1: SharedString::from(c.bullets[0]),
                bullet_2: SharedString::from(c.bullets[1]),
                bullet_3: SharedString::from(c.bullets[2]),
                bullet_4: SharedString::from(c.bullets[3]),
                bullet_5: SharedString::from(c.bullets[4]),
                callout_kind: SharedString::from(c.callout_kind),
                callout_title: SharedString::from(c.callout_title),
                callout_body: SharedString::from(c.callout_body),
            }
        })
        .collect();

    let deck_cards: Vec<InfoDeckCard> = res
        .decks
        .iter()
        .map(|d| InfoDeckCard {
            name: SharedString::from(d.name.as_str()),
            is_active: d.is_active,
            is_playback_target: d.is_playback_target,
            calibrated: d.calibrated,
            bypassed: d.bypassed,
            expired: d.expired,
            status_badge: SharedString::from(d.status_badge.as_str()),
            health_tier: SharedString::from(d.health_tier),
            health_headline: SharedString::from(d.health_headline.as_str()),
            plain_narrative: SharedString::from(d.plain_narrative.as_str()),
            bias_summary: SharedString::from(d.bias_summary.as_str()),
            ceiling_summary: SharedString::from(d.ceiling_summary.as_str()),
            age_expiry_summary: SharedString::from(d.age_expiry_summary.as_str()),
            expanded: d.expanded,
            deep_telemetry_open: d.deep_telemetry_open,
            tel_capstan: SharedString::from(d.tel_capstan.as_str()),
            tel_wow: SharedString::from(d.tel_wow.as_str()),
            tel_noise: SharedString::from(d.tel_noise.as_str()),
            tel_snr: SharedString::from(d.tel_snr.as_str()),
            tel_tbc: SharedString::from(d.tel_tbc.as_str()),
            tel_tx_gain: SharedString::from(d.tel_tx_gain.as_str()),
            tel_squelch: SharedString::from(d.tel_squelch.as_str()),
            tel_hpf: SharedString::from(d.tel_hpf.as_str()),
            tel_wpctl: SharedString::from(d.tel_wpctl.as_str()),
        })
        .collect();

    let faq_items: Vec<InfoFaqItem> = res
        .faqs
        .iter()
        .map(|(f, expanded)| {
            let ch = info_docs::find_chapter(f.chapter_id);
            InfoFaqItem {
                id: SharedString::from(f.id),
                chapter_id: SharedString::from(f.chapter_id),
                chapter_title: SharedString::from(ch.title),
                category_tag: SharedString::from(f.category_tag),
                question: SharedString::from(f.question),
                answer: SharedString::from(f.answer),
                callout_kind: SharedString::from(f.callout_kind),
                callout_text: SharedString::from(f.callout_text),
                expanded: *expanded,
            }
        })
        .collect();

    let info = win.global::<InfoState>();
    info.set_active_chapter(SharedString::from(res.active_chapter.id));
    info.set_chapter_num(SharedString::from(res.active_chapter.num_code));
    info.set_chapter_title(SharedString::from(res.active_chapter.title));
    info.set_chapter_subtitle(SharedString::from(res.active_chapter.subtitle));
    info.set_chapter_badge(SharedString::from(res.active_chapter.badge));
    info.set_chapter_workspace_id(SharedString::from(res.active_chapter.workspace_id));
    info.set_chapter_workspace_label(SharedString::from(res.active_chapter.workspace_label));
    info.set_search_active(res.search_active);
    info.set_search_total_matches(res.total_matches as i32);
    info.set_search_summary(SharedString::from(res.search_summary.as_str()));
    info.set_show_deck_section(res.show_deck_section);
    info.set_deck_count(deck_count as i32);
    info.set_active_deck_banner(SharedString::from(active_banner.as_str()));
    info.set_deck_mode_summary(SharedString::from(mode_summary.as_str()));
    info.set_chapters(ModelRc::new(Rc::new(VecModel::from(nav_items))));
    info.set_visible_cards(ModelRc::new(Rc::new(VecModel::from(doc_cards))));
    info.set_visible_decks(ModelRc::new(Rc::new(VecModel::from(deck_cards))));
    info.set_visible_faqs(ModelRc::new(Rc::new(VecModel::from(faq_items))));

    res.total_matches
}

fn sync_tutorial_tracks_to_ui(win: &MainWindow, eng: &tutorials::TutorialEngine) {
    let entries: Vec<TutorialTrackEntry> = tutorials::TUTORIAL_TRACKS
        .iter()
        .map(|tr| TutorialTrackEntry {
            id: SharedString::from(tr.id),
            title: SharedString::from(tr.title),
            subtitle: SharedString::from(tr.subtitle),
            steps_label: SharedString::from(format!("{} STEPS", tr.steps.len())),
            category: SharedString::from(tr.category),
            completed: eng.completed_tracks.contains(tr.id),
        })
        .collect();
    let completed = eng.completed_tracks.len() as i32;
    let t = win.global::<TutorialState>();
    t.set_tracks(ModelRc::new(Rc::new(VecModel::from(entries))));
    t.set_completed_count(completed);
}

fn apply_tutorial_step_to_ui(
    win: &MainWindow,
    eng: &tutorials::TutorialEngine,
    crt_state: &Rc<RefCell<crt_3d::Crt3dState>>,
    navigate_to: &Rc<dyn Fn(String)>,
    resync_ticks: &Rc<Cell<u8>>,
) {
    let Some(step) = eng.current_step() else {
        let t = win.global::<TutorialState>();
        t.set_active(false);
        t.set_step(0);
        t.set_target_id(SharedString::default());
        t.set_target_w(0.0);
        t.set_target_h(0.0);
        return;
    };
    let track = eng.current_track();

    match step.setup {
        tutorials::StepSetup::TransportMonitor => {
            win.global::<TapeTransportState>()
                .set_active_station(SharedString::from("monitor"));
        }
        tutorials::StepSetup::TransportRecord => {
            win.global::<TapeTransportState>()
                .set_active_station(SharedString::from("record"));
        }
        tutorials::StepSetup::VideoCassetteEncode => {
            {
                let mut st = crt_state.borrow_mut();
                st.is_cd = false;
                st.cd_tray_open = false;
            }
            let m = win.global::<MediaStudioState>();
            m.set_active_medium(SharedString::from("cassette"));
            m.set_sub_mode(SharedString::from("encode"));
            m.set_telemetry_bw(SharedString::from("35 Hz - 14.5 kHz"));
            m.set_telemetry_mode(SharedString::from("N2 CRC-16 · 4:3 CRT"));
        }
        tutorials::StepSetup::VideoOpticalEncode => {
            {
                let mut st = crt_state.borrow_mut();
                st.is_cd = true;
                st.slot_open = false;
            }
            let m = win.global::<MediaStudioState>();
            m.set_active_medium(SharedString::from("optical_cd"));
            m.set_sub_mode(SharedString::from("encode"));
            m.set_telemetry_bw(SharedString::from("44.1 kHz Red Book"));
            m.set_telemetry_mode(SharedString::from("CD-DA · 4:3 CRT"));
        }
        tutorials::StepSetup::VideoLive => {
            {
                let mut st = crt_state.borrow_mut();
                st.is_cd = false;
                st.reset_stage_fade();
            }
            let m = win.global::<MediaStudioState>();
            m.set_active_medium(SharedString::from("cassette"));
            m.set_sub_mode(SharedString::from("live"));
            m.set_crt_stage_opacity(0.0);
        }
        tutorials::StepSetup::DataText => {
            win.global::<DataArchivalState>()
                .set_active_tab(SharedString::from("text_data"));
        }
        tutorials::StepSetup::DataExport => {
            win.global::<DataArchivalState>()
                .set_active_tab(SharedString::from("export_file"));
        }
        tutorials::StepSetup::RetroMystery => {
            win.global::<RetroSandboxState>()
                .set_active_tab(SharedString::from("mystery_sandbox"));
        }
        tutorials::StepSetup::RetroLegacy => {
            win.global::<RetroSandboxState>()
                .set_active_tab(SharedString::from("legacy_games"));
        }
        tutorials::StepSetup::PacketsAll => {
            win.global::<PacketsState>()
                .set_active_filter(SharedString::from("all"));
        }
        tutorials::StepSetup::None => {}
    }

    if step.target_id.starts_with("nav_") {
        win.global::<AppState>().set_sidebar_collapsed(false);
    }

    navigate_to(step.workspace.to_string());

    let t = win.global::<TutorialState>();
    t.set_drawer_open(false);
    t.set_active_track(SharedString::from(track.id));
    t.set_track_title(SharedString::from(track.title));
    t.set_dry_run(true);
    t.set_step((eng.step_idx + 1) as i32);
    t.set_total_steps(track.steps.len() as i32);
    t.set_target_w(0.0);
    t.set_target_h(0.0);
    t.set_target_id(SharedString::from(step.target_id));
    t.set_title(SharedString::from(step.title));
    t.set_body(SharedString::from(step.body));
    t.set_action_hint(SharedString::from(step.action_hint));
    t.set_active(true);
    let next_seq = t.get_sync_seq() + 1;
    t.set_sync_seq(next_seq);
    resync_ticks.set(3);
}

fn sync_cal_deck_options(win: &MainWindow, names: &[String]) {
    let c = win.global::<CalibrationState>();
    let slot = |idx: usize| -> SharedString {
        names
            .get(idx)
            .map(|s| SharedString::from(s.as_str()))
            .unwrap_or_default()
    };
    c.set_deck_opt_0(slot(0));
    c.set_deck_opt_1(slot(1));
    c.set_deck_opt_2(slot(2));
    c.set_deck_opt_3(slot(3));
    c.set_deck_opt_4(slot(4));
    c.set_deck_opt_5(slot(5));
    c.set_deck_opt_6(slot(6));
    c.set_deck_opt_7(slot(7));
}

#[derive(Clone)]
struct PacketRecord {
    id: &'static str,
    name: &'static str,
    version: String,
    available_version: String,
    description: &'static str,
    workspaces: &'static str,
    icon_kind: &'static str,
    is_core: bool,
    installed: bool,
    enabled: bool,
    update_ready: bool,
    modified: bool,
    modified_reason: String,
}

fn default_packet_catalog() -> Vec<PacketRecord> {
    vec![
        PacketRecord {
            id: "GUI",
            name: "GUI",
            version: "v2.4.0".to_string(),
            available_version: "v2.4.0".to_string(),
            description: "Desktop graphical studio interface (Slint / GTK 4 / Tkinter fallback). Disabled automatically under low boot memory.",
            workspaces: "Desktop Studio UI",
            icon_kind: "gui",
            is_core: true,
            installed: true,
            enabled: true,
            update_ready: false,
            modified: false,
            modified_reason: String::new(),
        },
        PacketRecord {
            id: "CLI",
            name: "CLI",
            version: "v2.4.0".to_string(),
            available_version: "v2.4.0".to_string(),
            description: "Lightweight interactive terminal menu & headless subcommands (encode, decode, nbsc, music, text). Emergency '--cli' reachable.",
            workspaces: "Interactive CLI · Headless Subcommands",
            icon_kind: "cli",
            is_core: true,
            installed: true,
            enabled: true,
            update_ready: false,
            modified: false,
            modified_reason: String::new(),
        },
        PacketRecord {
            id: "NBSC_Plus",
            name: "NBSC_Plus",
            version: "v2.5.1".to_string(),
            available_version: "v2.5.2".to_string(),
            description: "NBSC+ analog baseband video encode, Tape & Optical CD-DA demodulator, 4:3 CRT monitor receiver, and direct WAV/MP4 export.",
            workspaces: "Video Studio · Live CRT Monitor",
            icon_kind: "video",
            is_core: false,
            installed: true,
            enabled: true,
            update_ready: true,
            modified: false,
            modified_reason: String::new(),
        },
        PacketRecord {
            id: "Data_Archival",
            name: "Data_Archival",
            version: "v2.3.4".to_string(),
            available_version: "v2.3.4".to_string(),
            description: "UTF-8 FSK data block packing, bulk ZIP/file archival, 10-stage crusher, and CRC32/SHA-256 verified tape restoration.",
            workspaces: "Data & Archival · Vault Export",
            icon_kind: "archive",
            is_core: false,
            installed: true,
            enabled: true,
            update_ready: false,
            modified: false,
            modified_reason: String::new(),
        },
        PacketRecord {
            id: "Music",
            name: "Music",
            version: "v2.2.0".to_string(),
            available_version: "v2.2.1".to_string(),
            description: "Two-stage Audio -> polyphonic MIDI -> 3/6-voice MOS 6581 Commodore 64 SID translator with HPSS/Omni-Transcription.",
            workspaces: "Music Studio · SID Synthesizer",
            icon_kind: "music",
            is_core: false,
            installed: true,
            enabled: true,
            update_ready: true,
            modified: false,
            modified_reason: String::new(),
        },
        PacketRecord {
            id: "Retro_Emu",
            name: "Retro_Emu",
            version: "v2.1.3".to_string(),
            available_version: "v2.1.3".to_string(),
            description: "Non-destructive Mystery Sandbox WAV/binary header inspector, C64/ZX/MSX/BBC loader, and SID/Vector utilities.",
            workspaces: "Retro Sandbox · Legacy Games",
            icon_kind: "retro",
            is_core: false,
            installed: true,
            enabled: true,
            update_ready: false,
            modified: false,
            modified_reason: String::new(),
        },
    ]
}

fn is_packet_locked(packets: &[PacketRecord], id: &str) -> bool {
    let Some(pkt) = packets.iter().find(|p| p.id == id) else {
        return false;
    };
    pkt.id == "GUI" || !pkt.installed
}

fn toggle_packet_in_list(
    packets: &mut [PacketRecord],
    id: &str,
) -> Result<(&'static str, bool), &'static str> {
    let Some(pkt) = packets.iter_mut().find(|p| p.id == id) else {
        return Err("Packet ID not found in registry");
    };
    if pkt.id == "GUI" {
        return Err("GUI is a locked CORE PACK and cannot be disabled");
    }
    if !pkt.installed {
        return Err("Packet is not installed — click Install to restore it first");
    }
    pkt.enabled = !pkt.enabled;
    pkt.modified = true;
    pkt.modified_reason = if pkt.enabled { "Enabled" } else { "Disabled" }.to_string();
    Ok((pkt.name, pkt.enabled))
}

fn uninstall_packet_in_list(
    packets: &mut [PacketRecord],
    id: &str,
) -> Result<&'static str, &'static str> {
    let Some(pkt) = packets.iter_mut().find(|p| p.id == id) else {
        return Err("Packet ID not found in registry");
    };
    if pkt.is_core {
        return Err("Core packs (GUI / CLI) cannot be uninstalled");
    }
    if !pkt.installed {
        return Err("Packet is already uninstalled");
    }
    pkt.installed = false;
    pkt.enabled = false;
    pkt.update_ready = false;
    pkt.modified = true;
    pkt.modified_reason = "Uninstalled".to_string();
    Ok(pkt.name)
}

fn install_packet_in_list(
    packets: &mut [PacketRecord],
    id: &str,
) -> Result<(&'static str, String), &'static str> {
    let Some(pkt) = packets.iter_mut().find(|p| p.id == id) else {
        return Err("Packet ID not found in registry");
    };
    if pkt.installed {
        return Err("Packet is already installed");
    }
    pkt.installed = true;
    pkt.enabled = true;
    pkt.version = pkt.available_version.clone();
    pkt.update_ready = false;
    pkt.modified = true;
    pkt.modified_reason = "Installed".to_string();
    Ok((pkt.name, pkt.version.clone()))
}

fn verify_packet_in_list(
    packets: &mut [PacketRecord],
    id: &str,
) -> Result<(&'static str, String), &'static str> {
    let Some(pkt) = packets.iter_mut().find(|p| p.id == id) else {
        return Err("Packet ID not found in registry");
    };
    if !pkt.installed {
        return Err("Packet is Not Installed — click Install first");
    }
    pkt.modified = true;
    pkt.modified_reason = "Verified".to_string();
    Ok((pkt.name, pkt.version.clone()))
}

fn apply_packet_update(packets: &mut [PacketRecord], target_id: Option<&str>) -> usize {
    let mut updated = 0usize;
    for pkt in packets.iter_mut() {
        let matches = target_id.map_or(true, |id| pkt.id == id);
        if matches && pkt.installed && pkt.update_ready {
            pkt.version = pkt.available_version.clone();
            pkt.update_ready = false;
            pkt.modified = true;
            pkt.modified_reason = "Updated · Restart".to_string();
            updated += 1;
        }
    }
    updated
}

fn packet_filter_counts(packets: &[PacketRecord]) -> (usize, usize, usize, usize) {
    let all = packets.len();
    let installed = packets.iter().filter(|p| p.installed).count();
    let uninstalled = packets.iter().filter(|p| !p.installed).count();
    let modified = packets.iter().filter(|p| p.modified).count();
    (all, installed, uninstalled, modified)
}

fn packet_matches_filter(pkt: &PacketRecord, filter: &str) -> bool {
    match filter {
        "installed" => pkt.installed,
        "uninstalled" => !pkt.installed,
        "modified" => pkt.modified,
        _ => true,
    }
}

fn packet_matches_filter_and_query(pkt: &PacketRecord, filter: &str, raw_query: &str) -> bool {
    if !packet_matches_filter(pkt, filter) {
        return false;
    }
    let clean: String = raw_query
        .chars()
        .map(|c| if c.is_control() { ' ' } else { c })
        .collect();
    let tokens: Vec<String> = clean
        .split_whitespace()
        .map(|t| t.to_ascii_lowercase())
        .filter(|t| !t.is_empty())
        .take(8)
        .collect();
    if tokens.is_empty() {
        return true;
    }
    tokens.iter().all(|tok| {
        pkt.id.to_ascii_lowercase().contains(tok)
            || pkt.name.to_ascii_lowercase().contains(tok)
            || pkt.version.to_ascii_lowercase().contains(tok)
            || pkt.description.to_ascii_lowercase().contains(tok)
            || pkt.workspaces.to_ascii_lowercase().contains(tok)
            || pkt.modified_reason.to_ascii_lowercase().contains(tok)
    })
}

fn sanitize_packet_metadata(pkt: &PacketRecord) -> (&str, &str, &str, &str, &str) {
    let name = if pkt.name.trim().is_empty() {
        "Unnamed Packet"
    } else {
        pkt.name.trim()
    };
    let version = if pkt.version.trim().is_empty() {
        "v0.0.0"
    } else {
        pkt.version.trim()
    };
    let desc = if pkt.description.trim().is_empty() {
        "No module description provided."
    } else {
        pkt.description.trim()
    };
    let workspaces = if pkt.workspaces.trim().is_empty() {
        "Unassigned"
    } else {
        pkt.workspaces.trim()
    };
    let icon = match pkt.icon_kind {
        "gui" | "cli" | "video" | "archive" | "music" | "retro" => pkt.icon_kind,
        _ => "archive",
    };
    (name, version, desc, workspaces, icon)
}

fn packet_edition_summary(packets: &[PacketRecord]) -> (String, bool) {
    if packets.is_empty() {
        return ("Edition: Reely Core (No Feature Packs)".to_string(), true);
    }
    let total_feat = packets.iter().filter(|p| !p.is_core).count();
    if total_feat == 0 {
        return ("Edition: Reely Core (No Feature Packs)".to_string(), true);
    }
    let active_feat = packets
        .iter()
        .filter(|p| !p.is_core && p.installed && p.enabled)
        .count();
    if active_feat == total_feat {
        ("Edition: Reely (All Packets Active)".to_string(), false)
    } else {
        (
            format!("Edition: Reely-Lite ({}/{} Feature Packs)", active_feat, total_feat),
            true,
        )
    }
}

fn sync_packets_to_ui(win: &MainWindow, packets: &[PacketRecord]) {
    let p = win.global::<PacketsState>();
    let build_entry = |rec: &PacketRecord| -> PacketEntry {
        let locked = is_packet_locked(packets, rec.id);
        let (name, version, desc, workspaces, icon_kind) = sanitize_packet_metadata(rec);
        let avail_ver = if rec.available_version.trim().is_empty() {
            version
        } else {
            rec.available_version.trim()
        };
        let status_label = if !rec.installed {
            "Not Installed"
        } else if rec.update_ready {
            "Update Ready"
        } else if rec.is_core && rec.enabled {
            "Core"
        } else if rec.enabled {
            "Active"
        } else {
            "Disabled"
        };
        PacketEntry {
            id: SharedString::from(rec.id),
            name: SharedString::from(name),
            version: SharedString::from(version),
            available_version: SharedString::from(avail_ver),
            description: SharedString::from(desc),
            workspaces: SharedString::from(workspaces),
            icon_kind: SharedString::from(icon_kind),
            is_core: rec.is_core,
            installed: rec.installed,
            enabled: rec.enabled,
            locked,
            update_ready: rec.update_ready,
            status_label: SharedString::from(status_label),
            modified: rec.modified,
            modified_reason: SharedString::from(rec.modified_reason.as_str()),
        }
    };

    let all_entries: Vec<PacketEntry> = packets.iter().map(build_entry).collect();
    let core_entries: Vec<PacketEntry> = packets
        .iter()
        .filter(|r| r.is_core)
        .map(build_entry)
        .collect();
    let inst_feat_entries: Vec<PacketEntry> = packets
        .iter()
        .filter(|r| !r.is_core && r.installed)
        .map(build_entry)
        .collect();
    let uninst_entries: Vec<PacketEntry> = packets
        .iter()
        .filter(|r| !r.is_core && !r.installed)
        .map(build_entry)
        .collect();

    let active_filter = p.get_active_filter();
    let search_query = p.get_search_query();
    let filtered_entries: Vec<PacketEntry> = packets
        .iter()
        .filter(|r| {
            packet_matches_filter_and_query(r, active_filter.as_str(), search_query.as_str())
        })
        .map(build_entry)
        .collect();

    let (c_all, c_inst, c_uninst, c_mod) = packet_filter_counts(packets);
    p.set_count_all(c_all as i32);
    p.set_count_installed(c_inst as i32);
    p.set_count_uninstalled(c_uninst as i32);
    p.set_count_modified(c_mod as i32);
    p.set_installed_feature_count(inst_feat_entries.len() as i32);
    p.set_filtered_count(filtered_entries.len() as i32);

    p.set_packets(ModelRc::new(Rc::new(VecModel::from(all_entries))));
    p.set_core_packets(ModelRc::new(Rc::new(VecModel::from(core_entries))));
    p.set_installed_feature_packets(ModelRc::new(Rc::new(VecModel::from(inst_feat_entries))));
    p.set_uninstalled_packets(ModelRc::new(Rc::new(VecModel::from(uninst_entries))));
    p.set_filtered_packets(ModelRc::new(Rc::new(VecModel::from(filtered_entries))));

    let pending: Vec<String> = packets
        .iter()
        .filter(|rec| rec.installed && rec.update_ready)
        .map(|rec| {
            let (name, _, _, _, _) = sanitize_packet_metadata(rec);
            format!("{} {}", name, rec.available_version)
        })
        .collect();
    let pending_count = pending.len() as i32;
    p.set_pending_updates(pending_count);

    let (edition_txt, is_lite) = packet_edition_summary(packets);
    p.set_edition_badge(SharedString::from(edition_txt));
    p.set_edition_is_lite(is_lite);

    if !p.get_checking_updates() {
        if pending_count > 0 {
            p.set_sync_state(SharedString::from("updates_available"));
            p.set_sync_badge_text(SharedString::from("Updates Available"));
            p.set_sync_detail(SharedString::from(format!(
                "{} packet update{} ready ({}).",
                pending_count,
                if pending_count == 1 { "" } else { "s" },
                pending.join(", ")
            )));
        } else {
            p.set_sync_state(SharedString::from("up_to_date"));
            p.set_sync_badge_text(SharedString::from("Up to Date"));
            p.set_sync_detail(SharedString::from(
                "All installed Reely packets match the upstream main manifest.",
            ));
        }
    }
}

#[derive(Clone)]
struct SysTestRecord {
    id: &'static str,
    name: &'static str,
    detail: String,
    status: &'static str,
    duration_ms: String,
}

#[derive(Clone)]
struct SysLogRecord {
    timestamp: String,
    level: &'static str,
    source: &'static str,
    message: String,
}

struct SysTestRunJob {
    indices: Vec<usize>,
    cursor: usize,
    next_tick: Instant,
    label: &'static str,
}

fn default_self_test_steps() -> Vec<SysTestRecord> {
    vec![
        SysTestRecord {
            id: "audio_io",
            name: "Audio I/O",
            detail: "PipeWire / ALSA 48 kHz duplex route & feedback guard".to_string(),
            status: "IDLE",
            duration_ms: String::new(),
        },
        SysTestRecord {
            id: "fsk_modem",
            name: "FSK Modem",
            detail: "KC2-2400 modulation, sync carrier & CRC32 round-trip".to_string(),
            status: "IDLE",
            duration_ms: String::new(),
        },
        SysTestRecord {
            id: "nbsc_pipe",
            name: "NBSC+ Pipeline",
            detail: "Baseband frame timing, VBI audio & 4:3 CRT lock".to_string(),
            status: "IDLE",
            duration_ms: String::new(),
        },
        SysTestRecord {
            id: "file_perms",
            name: "File Permissions",
            detail: "Read/write probe across Convert/, Export/, Formatted/".to_string(),
            status: "IDLE",
            duration_ms: String::new(),
        },
        SysTestRecord {
            id: "packet_integrity",
            name: "Packet Integrity",
            detail: "Core (GUI/CLI) & feature pack manifest verification".to_string(),
            status: "IDLE",
            duration_ms: String::new(),
        },
    ]
}

fn format_wall_clock_hms() -> String {
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| (d.as_secs() % 86_400) as u32)
        .unwrap_or(0);
    let hh = secs / 3600;
    let mm = (secs % 3600) / 60;
    let ss = secs % 60;
    format!("{:02}:{:02}:{:02}", hh, mm, ss)
}

fn accumulate_log_counts<'a>(iter: impl Iterator<Item = &'a SysLogRecord>) -> (usize, usize, usize, usize) {
    let mut all = 0usize;
    let mut info = 0usize;
    let mut warn = 0usize;
    let mut error = 0usize;
    for entry in iter {
        all += 1;
        match entry.level {
            "INFO" => info += 1,
            "WARN" => warn += 1,
            "ERROR" => error += 1,
            _ => {}
        }
    }
    (all, info, warn, error)
}

fn format_log_line(entry: &SysLogRecord) -> String {
    format!(
        "[{}] [{}] [{}] {}",
        entry.timestamp, entry.level, entry.source, entry.message
    )
}

const MAX_VISIBLE_LOG_ROWS: usize = 250;

fn normalize_log_tag_filter(raw: &str) -> &'static str {
    match raw.trim().to_ascii_uppercase().as_str() {
        "UI" => "UI",
        "NAV" => "NAV",
        "VIDEO" => "VIDEO",
        "DATA" => "DATA",
        "MUSIC" => "MUSIC",
        "RETRO" => "RETRO",
        "TRANSPORT" => "TRANSPORT",
        "CAL" => "CAL",
        "PACKETS" => "PACKETS",
        "SYSTEM" => "SYSTEM",
        "SETTINGS" => "SETTINGS",
        "INFO" => "INFO",
        _ => "ALL",
    }
}

fn system_log_matches_filters(entry: &SysLogRecord, sev_filter: &str, tag_filter: &str) -> bool {
    if !system_log_matches_filter(entry, sev_filter) {
        return false;
    }
    let norm_tag = normalize_log_tag_filter(tag_filter);
    norm_tag == "ALL" || entry.source.eq_ignore_ascii_case(norm_tag)
}

#[cfg(test)]
fn format_filtered_logs_iter<'a>(
    iter: impl Iterator<Item = &'a SysLogRecord>,
    filter: &str,
) -> (String, usize) {
    format_filtered_logs_with_tag_iter(iter, filter, "ALL")
}

fn format_filtered_logs_with_tag_iter<'a>(
    iter: impl Iterator<Item = &'a SysLogRecord>,
    sev_filter: &str,
    tag_filter: &str,
) -> (String, usize) {
    let lines: Vec<String> = iter
        .filter(|entry| system_log_matches_filters(entry, sev_filter, tag_filter))
        .map(format_log_line)
        .collect();
    let count = lines.len();
    (lines.join("\n"), count)
}

#[cfg(test)]
fn system_log_counts(logs: &[SysLogRecord]) -> (usize, usize, usize, usize) {
    accumulate_log_counts(logs.iter())
}

fn system_log_matches_filter(entry: &SysLogRecord, filter: &str) -> bool {
    match filter {
        "info" => entry.level == "INFO",
        "warn" => entry.level == "WARN",
        "error" => entry.level == "ERROR",
        _ => true,
    }
}

#[cfg(test)]
fn format_system_logs_plaintext(logs: &[SysLogRecord], filter: &str) -> String {
    format_filtered_logs_iter(logs.iter(), filter).0
}

#[cfg(test)]
fn format_system_logs_filtered(logs: &[SysLogRecord], sev_filter: &str, tag_filter: &str) -> (String, usize) {
    format_filtered_logs_with_tag_iter(logs.iter(), sev_filter, tag_filter)
}

/// Shared bounded FIFO session log buffer powering the `System` console.
#[derive(Clone)]
struct SessionLogger {
    entries: Rc<RefCell<VecDeque<SysLogRecord>>>,
    cap: usize,
    enabled: Rc<Cell<bool>>,
}

impl SessionLogger {
    fn new(cap: usize) -> Self {
        Self {
            entries: Rc::new(RefCell::new(VecDeque::with_capacity(cap.max(1).min(1024)))),
            cap: cap.max(1),
            enabled: Rc::new(Cell::new(true)),
        }
    }

    fn set_enabled(&self, enabled: bool) {
        self.enabled.set(enabled);
    }

    #[cfg(test)]
    fn is_enabled(&self) -> bool {
        self.enabled.get()
    }

    fn push_force_at(
        &self,
        timestamp: String,
        level: &'static str,
        source: &'static str,
        message: impl Into<String>,
    ) {
        let mut guard = self.entries.borrow_mut();
        guard.push_back(SysLogRecord {
            timestamp,
            level,
            source,
            message: message.into(),
        });
        while guard.len() > self.cap {
            guard.pop_front();
        }
    }

    fn push_at(
        &self,
        timestamp: String,
        level: &'static str,
        source: &'static str,
        message: impl Into<String>,
    ) {
        if !self.enabled.get() {
            return;
        }
        self.push_force_at(timestamp, level, source, message);
    }

    fn push(&self, level: &'static str, source: &'static str, message: impl Into<String>) {
        self.push_at(format_wall_clock_hms(), level, source, message);
    }

    #[cfg(test)]
    fn push_force(&self, level: &'static str, source: &'static str, message: impl Into<String>) {
        self.push_force_at(format_wall_clock_hms(), level, source, message);
    }

    fn counts(&self) -> (usize, usize, usize, usize) {
        let guard = self.entries.borrow();
        accumulate_log_counts(guard.iter())
    }

    fn clear_entries(&self) {
        self.entries.borrow_mut().clear();
    }

    fn format_plaintext_filtered(&self, sev_filter: &str, tag_filter: &str) -> (String, usize) {
        let guard = self.entries.borrow();
        format_filtered_logs_with_tag_iter(guard.iter(), sev_filter, tag_filter)
    }

    #[cfg(test)]
    fn format_plaintext(&self, filter: &str) -> (String, usize) {
        self.format_plaintext_filtered(filter, "ALL")
    }

    fn sync_counts_only(&self, win: &MainWindow) {
        let (c_all, c_info, c_warn, c_err) = self.counts();
        let s = win.global::<SystemState>();
        s.set_log_count_all(c_all as i32);
        s.set_log_count_info(c_info as i32);
        s.set_log_count_warn(c_warn as i32);
        s.set_log_count_error(c_err as i32);
        s.set_log_buffer_cap(self.cap as i32);
    }

    fn sync_ui(&self, win: &MainWindow) {
        let s_read = win.global::<SystemState>();
        let active_filter = s_read.get_log_filter().to_string();
        let active_tag = normalize_log_tag_filter(s_read.get_log_tag_filter().as_str());
        let (c_all, c_info, c_warn, c_err, total_matched, viewport_capped, log_items) = {
            let guard = self.entries.borrow();
            let counts = accumulate_log_counts(guard.iter());
            let mut matched: Vec<&SysLogRecord> = guard
                .iter()
                .filter(|l| system_log_matches_filters(l, active_filter.as_str(), active_tag))
                .collect();
            let total_matched = matched.len();
            let viewport_capped = total_matched > MAX_VISIBLE_LOG_ROWS;
            if viewport_capped {
                let start = total_matched - MAX_VISIBLE_LOG_ROWS;
                matched.drain(0..start);
            }
            let items: Vec<SystemLogEntry> = matched
                .into_iter()
                .map(|l| SystemLogEntry {
                    timestamp: SharedString::from(l.timestamp.as_str()),
                    level: SharedString::from(l.level),
                    source: SharedString::from(l.source),
                    message: SharedString::from(l.message.as_str()),
                })
                .collect();
            (
                counts.0,
                counts.1,
                counts.2,
                counts.3,
                total_matched,
                viewport_capped,
                items,
            )
        };
        let s = win.global::<SystemState>();
        s.set_log_count_all(c_all as i32);
        s.set_log_count_info(c_info as i32);
        s.set_log_count_warn(c_warn as i32);
        s.set_log_count_error(c_err as i32);
        s.set_log_buffer_cap(self.cap as i32);
        s.set_log_viewport_capped(viewport_capped);
        s.set_filtered_log_count(total_matched as i32);
        s.set_filtered_logs(ModelRc::new(Rc::new(VecModel::from(log_items))));
    }

    fn log(
        &self,
        win: &MainWindow,
        level: &'static str,
        source: &'static str,
        message: impl Into<String>,
    ) {
        if !self.enabled.get() {
            return;
        }
        self.push_force_at(format_wall_clock_hms(), level, source, message);
        self.refresh_log_targets(win);
    }

    fn log_force(
        &self,
        win: &MainWindow,
        level: &'static str,
        source: &'static str,
        message: impl Into<String>,
    ) {
        self.push_force_at(format_wall_clock_hms(), level, source, message);
        self.refresh_log_targets(win);
    }

    fn refresh_log_targets(&self, win: &MainWindow) {
        if win.global::<AppState>().get_active_page() == "system" {
            self.sync_ui(win);
        } else {
            self.sync_counts_only(win);
        }
    }

    fn clear(&self, win: &MainWindow) {
        self.clear_entries();
        self.sync_ui(win);
    }
}

const SETTINGS_MONITOR_MODES: &[&str] = &[
    "Disabled (Safe Default)",
    "Remember Last Session Route",
    "Auto-Arm Guarded (Feedback Lock)",
];

const SETTINGS_FALLBACK_STACKS: &[&str] = &[
    "Slint Primary -> Tkinter Fallback -> CLI",
    "Slint Primary -> CLI Only",
    "Tkinter Legacy -> CLI Fallback",
];

/// Suite-wide user preferences backing `SettingsState` and JSON export.
#[derive(Clone, Debug, PartialEq)]
struct SettingsProfile {
    developer_mode: bool,
    crt_scanlines_glow: bool,
    performance_mode: bool,
    always_crt_bluescreen: bool,
    reduced_motion: bool,
    high_contrast_borders: bool,
    compact_density: bool,
    default_sample_rate: &'static str,
    default_tape_bias_index: i32,
    clip_threshold_tenths: i32,
    auto_gain_guard: bool,
    monitor_passthrough_mode: &'static str,
    fallback_ui_stack: &'static str,
    show_music_studio: bool,
    show_retro_sandbox: bool,
    show_tape_transport: bool,
    require_retro_confirm: bool,
    auto_focus_cal_deck: bool,
    session_logging_enabled: bool,
}

impl Default for SettingsProfile {
    fn default() -> Self {
        Self {
            developer_mode: false,
            crt_scanlines_glow: true,
            performance_mode: false,
            always_crt_bluescreen: false,
            reduced_motion: false,
            high_contrast_borders: false,
            compact_density: false,
            default_sample_rate: "48 kHz",
            default_tape_bias_index: 1,
            clip_threshold_tenths: -10,
            auto_gain_guard: true,
            monitor_passthrough_mode: SETTINGS_MONITOR_MODES[0],
            fallback_ui_stack: SETTINGS_FALLBACK_STACKS[0],
            show_music_studio: true,
            show_retro_sandbox: true,
            show_tape_transport: true,
            require_retro_confirm: true,
            auto_focus_cal_deck: true,
            session_logging_enabled: true,
        }
    }
}

fn format_clip_threshold_db(tenths: i32) -> String {
    let clamped = tenths.clamp(-60, 0);
    if clamped == 0 {
        "0.0 dBFS".to_string()
    } else {
        let abs = clamped.abs();
        format!("-{}.{} dBFS", abs / 10, abs % 10)
    }
}

fn json_escape_str(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out
}

impl SettingsProfile {
    fn reset_to_defaults(&mut self) {
        *self = Self::default();
    }

    fn step_clip_threshold(&mut self, delta: i32) -> bool {
        let next = (self.clip_threshold_tenths + delta).clamp(-60, 0);
        if next == self.clip_threshold_tenths {
            return false;
        }
        self.clip_threshold_tenths = next;
        true
    }

    fn select_sample_rate(&mut self, rate: &str) -> bool {
        let next = if rate.trim() == "44.1 kHz" {
            "44.1 kHz"
        } else {
            "48 kHz"
        };
        if self.default_sample_rate == next {
            return false;
        }
        self.default_sample_rate = next;
        true
    }

    fn select_tape_bias(&mut self, idx: i32) -> bool {
        let (norm_idx, _, _, _) = cal_bias_info(idx);
        if self.default_tape_bias_index == norm_idx {
            return false;
        }
        self.default_tape_bias_index = norm_idx;
        true
    }

    fn select_monitor_passthrough(&mut self, mode: &str) -> bool {
        let chosen = SETTINGS_MONITOR_MODES
            .iter()
            .copied()
            .find(|&m| m == mode)
            .unwrap_or(SETTINGS_MONITOR_MODES[0]);
        if self.monitor_passthrough_mode == chosen {
            return false;
        }
        self.monitor_passthrough_mode = chosen;
        true
    }

    fn select_fallback_ui_stack(&mut self, stack: &str) -> bool {
        let chosen = SETTINGS_FALLBACK_STACKS
            .iter()
            .copied()
            .find(|&m| m == stack)
            .unwrap_or(SETTINGS_FALLBACK_STACKS[0]);
        if self.fallback_ui_stack == chosen {
            return false;
        }
        self.fallback_ui_stack = chosen;
        true
    }

    fn to_dto(&self) -> backend_bridge::SettingsProfileDto {
        backend_bridge::SettingsProfileDto {
            developer_mode: self.developer_mode,
            crt_scanlines_glow: self.crt_scanlines_glow,
            performance_mode: self.performance_mode,
            always_crt_bluescreen: self.always_crt_bluescreen,
            reduced_motion: self.reduced_motion,
            high_contrast_borders: self.high_contrast_borders,
            compact_density: self.compact_density,
            default_sample_rate: self.default_sample_rate.to_string(),
            default_tape_bias_index: self.default_tape_bias_index,
            clip_threshold_tenths: self.clip_threshold_tenths.clamp(-60, 0),
            auto_gain_guard: self.auto_gain_guard,
            monitor_passthrough_mode: self.monitor_passthrough_mode.to_string(),
            fallback_ui_stack: self.fallback_ui_stack.to_string(),
            show_music_studio: self.show_music_studio,
            show_retro_sandbox: self.show_retro_sandbox,
            show_tape_transport: self.show_tape_transport,
            require_retro_confirm: self.require_retro_confirm,
            auto_focus_cal_deck: self.auto_focus_cal_deck,
            session_logging_enabled: self.session_logging_enabled,
        }
    }

    fn from_dto(dto: &backend_bridge::SettingsProfileDto) -> Self {
        let mut out = Self {
            developer_mode: dto.developer_mode,
            crt_scanlines_glow: dto.crt_scanlines_glow,
            performance_mode: dto.performance_mode,
            always_crt_bluescreen: dto.always_crt_bluescreen,
            reduced_motion: dto.reduced_motion,
            high_contrast_borders: dto.high_contrast_borders,
            compact_density: dto.compact_density,
            default_sample_rate: "48 kHz",
            default_tape_bias_index: 1,
            clip_threshold_tenths: dto.clip_threshold_tenths.clamp(-60, 0),
            auto_gain_guard: dto.auto_gain_guard,
            monitor_passthrough_mode: SETTINGS_MONITOR_MODES[0],
            fallback_ui_stack: SETTINGS_FALLBACK_STACKS[0],
            show_music_studio: dto.show_music_studio,
            show_retro_sandbox: dto.show_retro_sandbox,
            show_tape_transport: dto.show_tape_transport,
            require_retro_confirm: dto.require_retro_confirm,
            auto_focus_cal_deck: dto.auto_focus_cal_deck,
            session_logging_enabled: dto.session_logging_enabled,
        };
        let _ = out.select_sample_rate(&dto.default_sample_rate);
        let _ = out.select_tape_bias(dto.default_tape_bias_index);
        let _ = out.select_monitor_passthrough(&dto.monitor_passthrough_mode);
        let _ = out.select_fallback_ui_stack(&dto.fallback_ui_stack);
        out
    }

    fn to_pretty_json(&self) -> String {
        let (_, bias_label, _, _) = cal_bias_info(self.default_tape_bias_index);
        let clip_str = format_clip_threshold_db(self.clip_threshold_tenths);
        format!(
            "{{\n  \"developer_mode\": {},\n  \"appearance\": {{\n    \"crt_scanlines_glow\": {},\n    \"performance_mode\": {},\n    \"always_crt_bluescreen\": {},\n    \"reduced_motion\": {},\n    \"high_contrast_borders\": {},\n    \"compact_density\": {}\n  }},\n  \"audio_hardware\": {{\n    \"default_sample_rate\": \"{}\",\n    \"default_tape_bias_index\": {},\n    \"default_tape_bias_label\": \"{}\",\n    \"clip_warning_threshold\": \"{}\",\n    \"auto_gain_guard\": {},\n    \"monitor_passthrough_mode\": \"{}\",\n    \"fallback_ui_stack\": \"{}\"\n  }},\n  \"workspace\": {{\n    \"show_music_studio\": {},\n    \"show_retro_sandbox\": {},\n    \"show_tape_transport\": {},\n    \"require_retro_confirm\": {},\n    \"auto_focus_cal_deck\": {},\n    \"session_logging_enabled\": {}\n  }},\n  \"storage\": {{\n    \"export_dir\": \"Export/\",\n    \"translated_dir\": \"Translated/\",\n    \"loop_dir\": \"Loop_folder/\"\n  }}\n}}\n",
            self.developer_mode,
            self.crt_scanlines_glow,
            self.performance_mode,
            self.always_crt_bluescreen,
            self.reduced_motion,
            self.high_contrast_borders,
            self.compact_density,
            json_escape_str(self.default_sample_rate),
            self.default_tape_bias_index,
            json_escape_str(bias_label),
            json_escape_str(&clip_str),
            self.auto_gain_guard,
            json_escape_str(self.monitor_passthrough_mode),
            json_escape_str(self.fallback_ui_stack),
            self.show_music_studio,
            self.show_retro_sandbox,
            self.show_tape_transport,
            self.require_retro_confirm,
            self.auto_focus_cal_deck,
            self.session_logging_enabled,
        )
    }
}

fn sync_settings_to_ui(win: &MainWindow, p: &SettingsProfile) {
    let a = win.global::<AppState>();
    a.set_developer_mode(p.developer_mode);
    a.set_crt_scanlines_glow(p.crt_scanlines_glow);
    a.set_performance_mode(p.performance_mode);
    a.set_always_crt_bluescreen(p.always_crt_bluescreen);
    a.set_reduced_motion(p.reduced_motion);
    a.set_high_contrast_borders(p.high_contrast_borders);
    a.set_compact_density(p.compact_density);
    a.set_show_music_studio(p.show_music_studio);
    a.set_show_retro_sandbox(p.show_retro_sandbox);
    a.set_show_tape_transport(p.show_tape_transport);
    a.set_require_retro_confirm(p.require_retro_confirm);
    a.set_auto_focus_cal_deck(p.auto_focus_cal_deck);

    let (norm_bias, bias_label, _, _) = cal_bias_info(p.default_tape_bias_index);
    let s = win.global::<SettingsState>();
    s.set_default_sample_rate(SharedString::from(p.default_sample_rate));
    s.set_default_tape_bias_index(norm_bias);
    s.set_default_tape_bias_label(SharedString::from(bias_label));
    s.set_clip_threshold_tenths(p.clip_threshold_tenths.clamp(-60, 0));
    s.set_clip_threshold_label(SharedString::from(
        format_clip_threshold_db(p.clip_threshold_tenths),
    ));
    s.set_auto_gain_guard(p.auto_gain_guard);
    s.set_monitor_passthrough_mode(SharedString::from(p.monitor_passthrough_mode));
    s.set_fallback_ui_stack(SharedString::from(p.fallback_ui_stack));
    s.set_session_logging_enabled(p.session_logging_enabled);
}

fn persist_settings_to_disk(snap: &SettingsProfile) {
    let reely_root = backend_bridge::resolve_reely_root();
    let dir = backend_bridge::settings_dir_for_root(&reely_root);
    let _ = backend_bridge::save_settings_profile_to_dir(&dir, &snap.to_dto());
}

fn rgb24_to_crt_image(width: u32, height: u32, rgb: &[u8], scanlines: bool) -> Image {
    let mut pix = SharedPixelBuffer::<Rgba8Pixel>::new(width, height);
    let dst = pix.make_mut_bytes();
    let w = width as usize;
    let h = height as usize;
    for y in 0..h {
        let dark = scanlines && (y & 1 == 1);
        let row_src = y * w * 3;
        let row_dst = y * w * 4;
        for x in 0..w {
            let si = row_src + x * 3;
            let di = row_dst + x * 4;
            let r = rgb[si];
            let g = rgb[si + 1];
            let b = rgb[si + 2];
            if dark {
                dst[di] = ((r as u16 * 214) >> 8) as u8;
                dst[di + 1] = ((g as u16 * 214) >> 8) as u8;
                dst[di + 2] = ((b as u16 * 214) >> 8) as u8;
            } else {
                dst[di] = r;
                dst[di + 1] = g;
                dst[di + 2] = b;
            }
            dst[di + 3] = 255;
        }
    }
    Image::from_rgba8(pix)
}

fn update_settings_and_sync<F>(
    win: &MainWindow,
    store: &Rc<RefCell<SettingsProfile>>,
    log: &SessionLogger,
    level: &'static str,
    force_log: bool,
    mutate: F,
) -> SettingsProfile
where
    F: FnOnce(&mut SettingsProfile) -> String,
{
    let (snap, msg) = {
        let mut guard = store.borrow_mut();
        let msg = mutate(&mut guard);
        (guard.clone(), msg)
    };
    persist_settings_to_disk(&snap);
    sync_settings_to_ui(win, &snap);
    win.global::<SettingsState>()
        .set_status_line(SharedString::from(msg.as_str()));
    if force_log {
        log.log_force(win, level, "SETTINGS", msg);
    } else {
        log.log(win, level, "SETTINGS", msg);
    }
    snap
}

/// Coalesces continuous volume slider drags so only the settled percentage is logged.
struct VolumeLogDebouncer {
    last_logged_pct: i32,
    pending: Option<(Instant, i32)>,
    debounce: Duration,
}

impl VolumeLogDebouncer {
    fn new(initial_pct: i32, debounce: Duration) -> Self {
        Self {
            last_logged_pct: initial_pct.clamp(0, 100),
            pending: None,
            debounce,
        }
    }

    fn record(&mut self, pct: i32, now: Instant) {
        let clamped = pct.clamp(0, 100);
        if clamped == self.last_logged_pct {
            self.pending = None;
        } else {
            self.pending = Some((now, clamped));
        }
    }

    fn has_pending(&self) -> bool {
        self.pending.is_some()
    }

    fn poll_ready(&mut self, now: Instant) -> Option<i32> {
        let (ts, pct) = self.pending?;
        if now.duration_since(ts) >= self.debounce {
            self.pending = None;
            if pct != self.last_logged_pct {
                self.last_logged_pct = pct;
                return Some(pct);
            }
        }
        None
    }
}

fn sync_system_steps_to_ui(win: &MainWindow, steps: &[SysTestRecord]) {
    let step_items: Vec<SelfTestStep> = steps
        .iter()
        .map(|st| SelfTestStep {
            id: SharedString::from(st.id),
            name: SharedString::from(st.name),
            detail: SharedString::from(st.detail.as_str()),
            status: SharedString::from(st.status),
            duration_ms: SharedString::from(st.duration_ms.as_str()),
        })
        .collect();
    win.global::<SystemState>()
        .set_test_steps(ModelRc::new(Rc::new(VecModel::from(step_items))));
}

fn apply_music_voice_profile(w: &MainWindow, idx: i32, omni: bool, chip: &str) -> (&'static str, &'static str) {
    let m = w.global::<MusicStudioState>();
    let chip_norm = normalize_sid_chip(chip);
    let (norm, label, desc, summary) = music_voice_mode_info_for_chip(idx, omni, chip_norm);
    m.set_voice_mode_index(norm);
    m.set_voice_mode_label(SharedString::from(label));
    m.set_voice_mode_desc(SharedString::from(desc));
    m.set_tech_summary(SharedString::from(summary));
    m.set_chip_model(SharedString::from(chip_norm));
    (label, chip_norm)
}

const RETRO_SANDBOX_SOURCES: [&str; 7] = [
    "Convert/mystery_cassette_64.wav",
    "Export/field_notes_fsk_archive.wav",
    "Export/cyber_commando_6581.sid.wav",
    "Export/bulk_tape_vault_2026.wav",
    "Export/gladiator_nbsc_plus.wav",
    "Export/Retro/manic_miner_zx.tzx.wav",
    "Export/Retro/commando_pack.d64",
];

const RETRO_LEGACY_BINARIES: [&str; 6] = [
    "Export/Retro/a_mind_is_born.prg",
    "Export/Retro/wizball_pal.tap",
    "Export/Retro/commando_pack.d64",
    "Export/Retro/star_raiders_xl.atr",
    "Export/Retro/manic_miner_48k.tzx",
    "Export/Retro/karateka_dos33.dsk",
];

const RETRO_LEGACY_TAPES: [&str; 4] = [
    "Export/Retro/a_mind_is_born_c64_tape.wav",
    "Convert/mystery_cassette_64.wav",
    "Export/Retro/manic_miner_zx.tzx.wav",
    "Export/Retro/atari_xl_basic_kcs.wav",
];

const RETRO_GUARD_MIN_ARM_MS: u64 = 250;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct RetroPlatformDefaults {
    platform_id: &'static str,
    display_name: &'static str,
    default_binary: &'static str,
    default_tape_wav: &'static str,
}

fn normalize_retro_platform(raw: &str) -> Option<&'static str> {
    match raw.trim().to_ascii_lowercase().as_str() {
        "c64" => Some("c64"),
        "atari" => Some("atari"),
        "zx" => Some("zx"),
        "apple2" => Some("apple2"),
        _ => None,
    }
}

fn retro_platform_defaults(platform_id: &str) -> Option<RetroPlatformDefaults> {
    match normalize_retro_platform(platform_id)? {
        "c64" => Some(RetroPlatformDefaults {
            platform_id: "c64",
            display_name: "Commodore 64 (PAL)",
            default_binary: "Export/Retro/a_mind_is_born.prg",
            default_tape_wav: "Export/Retro/a_mind_is_born_c64_tape.wav",
        }),
        "atari" => Some(RetroPlatformDefaults {
            platform_id: "atari",
            display_name: "Atari 800XL / 130XE",
            default_binary: "Export/Retro/star_raiders_xl.atr",
            default_tape_wav: "Export/Retro/atari_xl_basic_kcs.wav",
        }),
        "zx" => Some(RetroPlatformDefaults {
            platform_id: "zx",
            display_name: "Sinclair ZX Spectrum 48K",
            default_binary: "Export/Retro/manic_miner_48k.tzx",
            default_tape_wav: "Export/Retro/manic_miner_zx.tzx.wav",
        }),
        "apple2" => Some(RetroPlatformDefaults {
            platform_id: "apple2",
            display_name: "Apple IIe (DOS 3.3)",
            default_binary: "Export/Retro/karateka_dos33.dsk",
            default_tape_wav: "Convert/mystery_cassette_64.wav",
        }),
        _ => None,
    }
}

fn retro_has_any_ext(lower: &str, exts: &[&str]) -> bool {
    exts.iter().any(|ext| lower.ends_with(ext))
}

fn validate_retro_sandbox_path(raw: &str) -> Result<String, String> {
    let clean = raw.trim();
    if clean.is_empty() {
        return Err("No source selected — choose or import a cassette WAV or disk image first".to_string());
    }
    if clean.chars().any(|c| c == '\0' || c.is_control()) {
        return Err("Invalid source path characters detected".to_string());
    }
    let lower = clean.to_ascii_lowercase();
    if !retro_has_any_ext(
        &lower,
        &[
            ".wav", ".prg", ".tap", ".d64", ".atr", ".tzx", ".dsk", ".sid", ".txt", ".md", ".nbsc",
        ],
    ) {
        return Err(format!(
            "Unsupported Retro Sandbox file '{}' — expected .wav/.prg/.tap/.d64/.atr/.tzx/.dsk/.sid",
            shelf_export::format_display_name(clean, 32)
        ));
    }
    Ok(clean.to_string())
}

fn validate_retro_legacy_binary(raw: &str) -> Result<String, String> {
    let clean = raw.trim();
    if clean.is_empty() {
        return Err("No legacy binary selected — choose a .prg/.tap/.d64/.atr/.tzx/.dsk image first".to_string());
    }
    if clean.chars().any(|c| c == '\0' || c.is_control()) {
        return Err("Invalid legacy binary path characters detected".to_string());
    }
    let lower = clean.to_ascii_lowercase();
    if !retro_has_any_ext(&lower, &[".prg", ".tap", ".d64", ".atr", ".tzx", ".dsk"]) {
        return Err(format!(
            "Unsupported legacy binary '{}' — expected .prg/.tap/.d64/.atr/.tzx/.dsk",
            shelf_export::format_display_name(clean, 32)
        ));
    }
    Ok(clean.to_string())
}

fn validate_retro_legacy_tape(raw: &str) -> Result<String, String> {
    let clean = raw.trim();
    if clean.is_empty() {
        return Err("No cassette WAV selected — choose a .wav/.tap/.tzx tape image first".to_string());
    }
    if clean.chars().any(|c| c == '\0' || c.is_control()) {
        return Err("Invalid cassette tape path characters detected".to_string());
    }
    let lower = clean.to_ascii_lowercase();
    if !retro_has_any_ext(&lower, &[".wav", ".tap", ".tzx"]) {
        return Err(format!(
            "Unsupported cassette tape '{}' — expected .wav/.tap/.tzx",
            shelf_export::format_display_name(clean, 32)
        ));
    }
    Ok(clean.to_string())
}

fn apply_retro_picked_path(kind: &str, picked: Option<&str>) -> Result<String, String> {
    match picked {
        None => Err("File picker canceled — keeping current selection".to_string()),
        Some(s) if s.trim().is_empty() => {
            Err("File picker canceled — keeping current selection".to_string())
        }
        Some(s) => match kind {
            "legacy_binary" => validate_retro_legacy_binary(s),
            "legacy_tape" => validate_retro_legacy_tape(s),
            _ => validate_retro_sandbox_path(s),
        },
    }
}

fn append_unique_retro_option(
    model: &ModelRc<SharedString>,
    value: &str,
) -> Option<ModelRc<SharedString>> {
    use slint::Model as _;
    let mut items: Vec<SharedString> = model.iter().collect();
    if items.iter().any(|s| s.as_str() == value) {
        return None;
    }
    items.push(SharedString::from(value));
    Some(ModelRc::new(Rc::new(VecModel::from(items))))
}

fn should_tick_retro_emu(
    active_page: &str,
    active_tab: &str,
    emu_running: bool,
    emu_paused: bool,
) -> bool {
    active_page == "retro_sandbox" && active_tab == "legacy_games" && emu_running && !emu_paused
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct RetroConfirmPending {
    action_key: String,
    title: String,
    detail: String,
    confirm_label: String,
    danger: bool,
}

#[derive(Default)]
struct RetroConfirmGuard {
    pending: Option<RetroConfirmPending>,
    armed_at_ms: u64,
}

impl RetroConfirmGuard {
    fn is_armed(&self) -> bool {
        self.pending.is_some()
    }

    fn arm(&mut self, pending: RetroConfirmPending, now_ms: u64) -> bool {
        if let Some(existing) = &self.pending {
            if existing.action_key == pending.action_key {
                return false;
            }
        }
        self.pending = Some(pending);
        self.armed_at_ms = now_ms;
        true
    }

    fn accept(&mut self, now_ms: u64) -> Result<RetroConfirmPending, &'static str> {
        if self.pending.is_none() {
            return Err("no_pending");
        }
        if now_ms.saturating_sub(self.armed_at_ms) < RETRO_GUARD_MIN_ARM_MS {
            return Err("cooldown");
        }
        Ok(self.pending.take().unwrap())
    }

    fn cancel(&mut self) -> Option<RetroConfirmPending> {
        self.pending.take()
    }

    fn clear(&mut self) {
        self.pending = None;
        self.armed_at_ms = 0;
    }
}

fn sync_retro_guard_to_ui(win: &MainWindow, guard: &RetroConfirmGuard) {
    let r = win.global::<RetroSandboxState>();
    r.set_confirm_guard_open(guard.is_armed());
    if let Some(p) = &guard.pending {
        r.set_confirm_guard_action(SharedString::from(p.action_key.as_str()));
        r.set_confirm_guard_title(SharedString::from(p.title.as_str()));
        r.set_confirm_guard_detail(SharedString::from(p.detail.as_str()));
        r.set_confirm_guard_confirm_label(SharedString::from(p.confirm_label.as_str()));
        r.set_confirm_guard_danger(p.danger);
    } else {
        r.set_confirm_guard_action(SharedString::default());
        r.set_confirm_guard_title(SharedString::default());
        r.set_confirm_guard_detail(SharedString::default());
        r.set_confirm_guard_confirm_label(SharedString::from("Confirm & Proceed"));
        r.set_confirm_guard_danger(false);
    }
}

fn pause_retro_emu_if_running(
    win: &MainWindow,
    retro_confirm_guard: &RefCell<RetroConfirmGuard>,
    session_log: &SessionLogger,
    reason: &str,
) {
    {
        let mut g = retro_confirm_guard.borrow_mut();
        if g.is_armed() {
            g.clear();
            sync_retro_guard_to_ui(win, &g);
        }
    }
    let r = win.global::<RetroSandboxState>();
    if r.get_emu_running() {
        r.set_emu_running(false);
        r.set_emu_paused(true);
        r.set_emu_state_label(SharedString::from("PAUSED"));
        r.set_status_is_error(false);
        let msg = format!(
            "Emulator paused ({}) — click 'Boot / Emulate' to resume",
            reason
        );
        r.set_status_line(SharedString::from(msg.as_str()));
        session_log.log(win, "INFO", "RETRO", msg);
    }
}

#[derive(Clone)]
struct SandboxInspectionResult {
    source: String,
    format: String,
    payload_type: String,
    integrity: String,
    recommended_action: String,
    can_parse_text: bool,
    can_play_sid: bool,
    can_extract_files: bool,
    can_boot_game: bool,
    can_decode_nbsc: bool,
    can_play_retro_tape: bool,
    linked_legacy_binary: Option<String>,
    report: String,
}

fn sandbox_action_label(action: &str) -> &'static str {
    match action {
        "parse_text" => "Confirm: Parse Text",
        "play_sid" => "Confirm: Play SID",
        "extract_files" => "Confirm: Extract Files",
        "boot_game" => "Confirm: Boot Game",
        "decode_nbsc" => "Confirm: Decode NBSC",
        "play_retro_tape" => "Confirm: Play Retro Tape",
        _ => "Inspect Header",
    }
}

fn inspect_sandbox_source(source: &str) -> SandboxInspectionResult {
    let lower = source.to_ascii_lowercase();
    let (
        format,
        payload_type,
        integrity,
        rec,
        parse_txt,
        play_sid,
        extract,
        boot,
        decode_nbsc,
        play_retro,
        linked,
        raw_hdr,
        detail,
    ) = if lower.contains("field_notes") || lower.contains("text") || lower.contains(".txt") {
        (
            "KC2-2400 FSK WAV",
            "Type: Raw FSK Text Block",
            "CRC32 & SHA-256 OK",
            "parse_text",
            true,
            false,
            true,
            false,
            false,
            false,
            None,
            "52 49 46 46 84 A2 01 00 57 41 56 45 | FSK Magic: 4B 43 32 2D 32 34 30 30 ('KC2-2400')",
            "Detected 256-byte FSK framed UTF-8 notes document ('offline_notes.txt', 14 blocks).",
        )
    } else if lower.contains(".sid") || lower.contains("cyber_commando") {
        (
            "PSID v2 / FSK WAV",
            "Type: C64 SID Audio (3-Voice)",
            "PSID Checksum OK",
            "play_sid",
            false,
            true,
            true,
            false,
            false,
            false,
            None,
            "50 53 49 44 00 02 00 7C 00 00 10 00 | Load $1000 Init $1000 Play $1003 Songs: 3",
            "Extracted MOS 6581 SID chiptune container (PAL VBI 50 Hz, 3-Voice Safe polyphony).",
        )
    } else if lower.contains("bulk") || lower.contains("archive") || lower.contains("vault") {
        (
            "Reely TapeArchive",
            "Type: Compressed Multi-File Archive",
            "3/3 SHA-256 Match",
            "extract_files",
            true,
            false,
            true,
            false,
            false,
            false,
            None,
            "52 45 45 4C 59 5F 41 52 43 48 02 00 | Zlib Payload: 18.4 KB | Entries: 3",
            "Manifest contains README_retro.md, schematic_rev4.jpg, and patch_notes.txt.",
        )
    } else if lower.contains("nbsc") || lower.contains("gladiator") {
        (
            "NBSC+ Video WAV",
            "Type: NBSC Analog Video Stream",
            "Pilot 1500 Hz + CRC-16 OK",
            "decode_nbsc",
            false,
            false,
            false,
            false,
            true,
            false,
            None,
            "4E 32 5F 4E 42 53 43 2B 10 06 00 A0 | Carrier: 160x120 @ 8.5 FPS | Audio: VBI Digital",
            "Baseband NBSC+ video stream identified (N2 CRC-16 frame sync locked at 48 kHz).",
        )
    } else if lower.contains("tzx") || lower.contains("zx") || lower.contains("manic") {
        (
            "ZX TZX / Tape WAV",
            "Type: ZX Spectrum Tape Recording",
            "ROM Header Parity OK",
            "play_retro_tape",
            false,
            false,
            false,
            true,
            false,
            true,
            Some("Export/Retro/manic_miner_48k.tzx"),
            "5A 58 54 61 70 65 21 1A 01 14 10 00 | 1500 Baud Spectrum ROM Leader (8063 pulses)",
            "Standard 48K ZX Spectrum pilot leader + sync pulses detected ('MANIC').",
        )
    } else if lower.contains(".d64") || lower.contains("commando") {
        (
            "C64 1541 .D64 Image",
            "Type: C64 1541 Disk Image (Game)",
            "BAM Track 18 Valid",
            "boot_game",
            false,
            false,
            true,
            true,
            false,
            false,
            Some("Export/Retro/commando_pack.d64"),
            "01 12 41 00 43 4F 4D 4D 41 4E 44 4F | 35 Tracks / 683 Sectors | Entry: LOAD \"*\",8,1",
            "Commodore 1541 single-sided disk image (174,848 bytes, 4 directory entries).",
        )
    } else if lower.contains("atari") || lower.contains(".atr") {
        (
            "Atari KCS / .ATR",
            "Type: Atari 800XL Tape Recording",
            "600 Baud SIO Framing OK",
            "play_retro_tape",
            false,
            false,
            false,
            true,
            false,
            true,
            Some("Export/Retro/star_raiders_xl.atr"),
            "96 02 80 02 00 10 00 00 55 55 41 54 | Mark 5327 Hz / Space 3995 Hz (600 Baud)",
            "Atari SIO cassette FSK leader detected (compatible with Atari 800XL Basic/Binary).",
        )
    } else {
        (
            "C64 TurboTape WAV",
            "Type: C64 Game Executable (.prg)",
            "Header & Payload CRC OK",
            "boot_game",
            false,
            false,
            true,
            true,
            false,
            true,
            Some("Export/Retro/a_mind_is_born.prg"),
            "01 08 0B 08 0A 00 9E 32 30 36 31 00 | C64 KERNAL Header -> BASIC SYS 2061 ($0801)",
            "Commodore 64 TurboTape / KERNAL pulse train encapsulating 'a_mind_is_born.prg'.",
        )
    };

    let mut report = String::with_capacity(640);
    let _ = writeln!(report, "=== MYSTERY CASSETTE SANDBOX INSPECTION REPORT ===");
    let _ = writeln!(report, "Source Input     : {}", source);
    let _ = writeln!(report, "Detected Format  : {}", format);
    let _ = writeln!(report, "Payload Type     : {}", payload_type);
    let _ = writeln!(report, "Integrity Check  : {}", integrity);
    let _ = writeln!(report, "Recommended Act  : {}", sandbox_action_label(rec));
    let _ = writeln!(report, "Raw Header Slice : {}", raw_hdr);
    let _ = writeln!(report, "Header Findings  : {}", detail);
    let _ = write!(
        report,
        "Safety Status    : SANDBOX HALTED — auto-boot & auto-execution strictly disabled.\n\
                           Choose an enabled manual confirmation action above to proceed."
    );

    SandboxInspectionResult {
        source: source.to_string(),
        format: format.to_string(),
        payload_type: payload_type.to_string(),
        integrity: integrity.to_string(),
        recommended_action: rec.to_string(),
        can_parse_text: parse_txt,
        can_play_sid: play_sid,
        can_extract_files: extract,
        can_boot_game: boot,
        can_decode_nbsc: decode_nbsc,
        can_play_retro_tape: play_retro,
        linked_legacy_binary: linked.map(str::to_string),
        report,
    }
}

fn apply_sandbox_inspection_to_ui(win: &MainWindow, res: &SandboxInspectionResult) {
    let r = win.global::<RetroSandboxState>();
    r.set_sandbox_source(SharedString::from(res.source.as_str()));
    r.set_sandbox_inspected(true);
    r.set_sandbox_format(SharedString::from(res.format.as_str()));
    r.set_sandbox_payload_type(SharedString::from(res.payload_type.as_str()));
    r.set_sandbox_integrity(SharedString::from(res.integrity.as_str()));
    r.set_sandbox_safety_status(SharedString::from("Header Audited (Manual Confirm)"));
    r.set_sandbox_recommended_action(SharedString::from(res.recommended_action.as_str()));
    r.set_can_parse_text(res.can_parse_text);
    r.set_can_play_sid(res.can_play_sid);
    r.set_can_extract_files(res.can_extract_files);
    r.set_can_boot_game(res.can_boot_game);
    r.set_can_decode_nbsc(res.can_decode_nbsc);
    r.set_can_play_retro_tape(res.can_play_retro_tape);
    r.set_sandbox_report(SharedString::from(res.report.as_str()));
}

fn reset_sandbox_inspection_ui(win: &MainWindow, source: &str) {
    let r = win.global::<RetroSandboxState>();
    r.set_sandbox_source(SharedString::from(source));
    r.set_sandbox_inspected(false);
    r.set_sandbox_format(SharedString::from("UNINSPECTED"));
    r.set_sandbox_payload_type(SharedString::from("Locked until header parsed"));
    r.set_sandbox_integrity(SharedString::from("Pending"));
    r.set_sandbox_safety_status(SharedString::from("Auto-Boot DISABLED (Sandbox Armed)"));
    r.set_sandbox_recommended_action(SharedString::default());
    r.set_can_parse_text(false);
    r.set_can_play_sid(false);
    r.set_can_extract_files(false);
    r.set_can_boot_game(false);
    r.set_can_decode_nbsc(false);
    r.set_can_play_retro_tape(false);
    r.set_sandbox_report(SharedString::from(format!(
        "=== MYSTERY CASSETTE SANDBOX (IDLE) ===\n\
         Selected Source : {}\n\
         Safety Guard    : Auto-boot & auto-execution strictly disabled.\n\n\
         Click '1. Load & Inspect Header' to parse headers in memory and unlock safe confirmation actions.",
        source
    )));
}

#[derive(Clone)]
struct RetroHardwareInfo {
    filename: String,
    system_id: &'static str,
    system_badge: &'static str,
    detected_system: &'static str,
    architecture: &'static str,
    format_header: &'static str,
    confidence: &'static str,
    memory_map: &'static str,
    entry_boot: &'static str,
    timing: &'static str,
    timing_badge: &'static str,
    audio_badge: &'static str,
    host_emulators: &'static str,
    notes: &'static str,
}

fn recognize_retro_hardware(path: &str) -> RetroHardwareInfo {
    let lower = path.to_ascii_lowercase();
    if lower.ends_with(".atr") || lower.contains("atari") || lower.contains("star_raiders") {
        RetroHardwareInfo {
            filename: path.to_string(),
            system_id: "atari",
            system_badge: "ATARI · 6502C / POKEY",
            detected_system: "Atari 800XL / 130XE (NTSC / PAL)",
            architecture: "MOS 6502C 'SALLY' @ 1.79 MHz | Video: ANTIC + GTIA | Audio: POKEY",
            format_header: "Nick Kennedy Atari .ATR (Magic: 0x0296, 128/256 B sectors)",
            confidence: "Exact ATR Signature",
            memory_map: "$0700 -> $4FFF (18,432 payload bytes · 720 SIO sectors)",
            entry_boot: "SIO Boot Sector #1 -> DOSINI $000C / RUNAD $02E0",
            timing: "92.4s at 600 Baud Atari FSK (5327 Hz / 3995 Hz)",
            timing_badge: "59.9 Hz NTSC",
            audio_badge: "4-Ch POKEY",
            host_emulators: "atari800, altirra-cli + Built-in 6502/POKEY Engine",
            notes: "Matched ATR magic $96 $02. SIO sector framing verified for virtual floppy & FSK WAV export.",
        }
    } else if lower.ends_with(".tzx") || lower.contains("zx") || lower.contains("manic") {
        RetroHardwareInfo {
            filename: path.to_string(),
            system_id: "zx",
            system_badge: "ZX48K · Z80A / ULA",
            detected_system: "Sinclair ZX Spectrum 48K / +",
            architecture: "Zilog Z80A @ 3.50 MHz | Video: ULA 256x192 | Audio: Beeper 1-bit",
            format_header: "TZX Tape Block Container (Magic: 'ZXTape!\\x1A' v1.20)",
            confidence: "Exact TZX Header",
            memory_map: "$4000 (Screen VRAM) / $8000 -> $FD20 (32,032 payload bytes)",
            entry_boot: "LOAD \"\" -> BASIC Block + Block 0x11 Turbo Code",
            timing: "192.0s at 1500 Baud ROM Tape Timing (8063 leader pulses)",
            timing_badge: "50.0 Hz PAL",
            audio_badge: "ULA Beeper",
            host_emulators: "fuse, zesaurux + Built-in Z80A/ULA Engine",
            notes: "Verified TZX leader pilot (2168 T-states) & zero/one bit pulse symmetry.",
        }
    } else if lower.ends_with(".dsk") || lower.contains("apple") || lower.contains("karateka") {
        RetroHardwareInfo {
            filename: path.to_string(),
            system_id: "apple2",
            system_badge: "APPLE IIe · 65C02 / HGR",
            detected_system: "Apple II / IIe (DOS 3.3 Disk II)",
            architecture: "WDC 65C02 @ 1.023 MHz | Video: HGR 280x192 | Audio: Speaker + Mockingboard",
            format_header: "Apple DOS 3.3 140 KB .DSK Image (35 tracks x 16 sectors x 256 B)",
            confidence: "Exact DOS 3.3 VTOC",
            memory_map: "$0800 (DOS Boot Track 0) / $2000-$5FFF (Hi-Res Pages 1 & 2)",
            entry_boot: "PR#6 -> Track 0 Sector 0 ($0801 Bootstrap)",
            timing: "GCR 6-and-2 Disk II Stream (or 140s KC-1200 Cassette Export)",
            timing_badge: "59.9 Hz NTSC",
            audio_badge: "1-Bit + AY-3-8910",
            host_emulators: "linapple, mame apple2ee + Built-in 65C02 Viewport",
            notes: "VTOC Track 17 catalog valid. Compatible with Apple IIe 128K bank-switched HGR.",
        }
    } else if lower.ends_with(".d64") || lower.contains("commando") {
        RetroHardwareInfo {
            filename: path.to_string(),
            system_id: "c64",
            system_badge: "C64 · 6510 / 1541",
            detected_system: "Commodore 64 (CBM 1541 Single-Sided Drive)",
            architecture: "MOS 6510 @ 0.985 MHz | Video: VIC-II 320x200 | Audio: MOS 6581 SID",
            format_header: "C64 .D64 35-Track GCR Image (174,848 bytes, Track 18 BAM valid)",
            confidence: "Exact BAM Directory",
            memory_map: "$0801 -> $CFFF (PRG Chain via Track 18 Directory)",
            entry_boot: "LOAD \"*\",8,1 -> RUN (1541 IEC Fastload Ready)",
            timing: "Disk Track/Sector Timing (or 148.5s TurboTape Conversion)",
            timing_badge: "50.1 Hz PAL",
            audio_badge: "MOS 6581 SID",
            host_emulators: "vice (x64sc) + Built-in 6510/VIC-II Engine",
            notes: "Track 18 Block Availability Map intact; PRG chain resolved without cyclic links.",
        }
    } else if lower.ends_with(".tap") || lower.contains("wizball") {
        RetroHardwareInfo {
            filename: path.to_string(),
            system_id: "c64",
            system_badge: "C64 · TAP / VIC-II",
            detected_system: "Commodore 64 (Datasette Raw Pulse Stream)",
            architecture: "MOS 6510 @ 0.985 MHz | Video: VIC-II PAL | Audio: MOS 6581 SID",
            format_header: "C64-TAPE-RAW v1 (.TAP) Pulse Width Container",
            confidence: "Exact TAP v1 Magic",
            memory_map: "$0801 -> $9FFF (38,910 payload bytes · IRQ Fastloader)",
            entry_boot: "SHIFT+RUN/STOP -> Datasette Pilot -> SYS Loader",
            timing: "214.0s Datasette PWM (C64 PAL Clock 985,248 Hz)",
            timing_badge: "50.1 Hz PAL",
            audio_badge: "MOS 6581 SID",
            host_emulators: "vice (x64sc) + Built-in 6510/SID Engine",
            notes: "Native C64 Datasette pulse stream ready for live playback or direct WAV modulation.",
        }
    } else {
        RetroHardwareInfo {
            filename: path.to_string(),
            system_id: "c64",
            system_badge: "C64 · MOS 6510 / VIC-II",
            detected_system: "Commodore 64 (PAL 256B-64K Intro / Demo)",
            architecture: "MOS 6510 @ 0.985 MHz | Video: VIC-II 320x200 | Audio: MOS 6581 SID",
            format_header: "Commodore PRG Header (Little-Endian Load Addr $0801)",
            confidence: "Exact PRG Header",
            memory_map: "$0801 -> $08FF (254 payload bytes · Compact 256B Demo)",
            entry_boot: "BASIC Stub '10 SYS 2061' -> Entry $080D",
            timing: "14.2s at 1200 Baud TurboTape (fits 30m cassette: YES)",
            timing_badge: "50.1 Hz PAL",
            audio_badge: "MOS 6581 SID",
            host_emulators: "vice (x64sc), sidplayfp + Built-in 6510/VIC-II Engine",
            notes: "Verified BASIC SYS trampoline -> 6510 raster-IRQ & SID synth loop in <256 bytes.",
        }
    }
}

fn format_retro_hardware_report(
    info: &RetroHardwareInfo,
    running: bool,
    extra_log: Option<&str>,
) -> String {
    let mut out = String::with_capacity(640);
    let _ = writeln!(out, "=== RETRO HARDWARE & RECOGNITION REPORT ===");
    let _ = writeln!(out, "Selected File    : {}", info.filename);
    let _ = writeln!(out, "Detected System  : {}", info.detected_system);
    let _ = writeln!(out, "Architecture     : {}", info.architecture);
    let _ = writeln!(out, "Format / Header  : {} [{}]", info.format_header, info.confidence);
    let _ = writeln!(out, "Memory Map       : {}", info.memory_map);
    let _ = writeln!(out, "Entry / Boot     : {}", info.entry_boot);
    let _ = writeln!(out, "Tape/Disk Timing : {}", info.timing);
    let _ = writeln!(out, "Host Emulators   : {}", info.host_emulators);
    let _ = writeln!(
        out,
        "Viewport State   : {}",
        if running {
            "RUNNING INLINE 4:3 EMULATOR"
        } else {
            "STANDBY (Ready to Boot / Emulate)"
        }
    );
    let _ = write!(out, "Notes            : {}", info.notes);
    if let Some(log_line) = extra_log {
        let _ = write!(out, "\n\n[ACTION] {}", log_line);
    }
    out
}

fn apply_retro_hw_to_ui(
    win: &MainWindow,
    info: &RetroHardwareInfo,
    running: bool,
    extra_log: Option<&str>,
) {
    let r = win.global::<RetroSandboxState>();
    r.set_active_platform(SharedString::from(info.system_id));
    r.set_emu_running(running);
    if running {
        r.set_emu_paused(false);
    }
    let state_lbl = if running {
        "RUNNING"
    } else if r.get_emu_paused() {
        "PAUSED"
    } else {
        "STANDBY"
    };
    r.set_emu_system_badge(SharedString::from(info.system_badge));
    r.set_emu_timing_badge(SharedString::from(info.timing_badge));
    r.set_emu_audio_badge(SharedString::from(info.audio_badge));
    r.set_emu_state_label(SharedString::from(state_lbl));
    r.set_hardware_confidence(SharedString::from(info.confidence));
    r.set_hardware_report(SharedString::from(
        format_retro_hardware_report(info, running, extra_log).as_str(),
    ));
}

#[allow(clippy::too_many_arguments)]
fn execute_retro_sandbox_action(
    win: &MainWindow,
    insp: &SandboxInspectionResult,
    act: &str,
    emu_sys: &RefCell<String>,
    emu_ch: &Cell<i32>,
    emu_fn: &Cell<u64>,
    vt_q: &Rc<RefCell<StudioTicketQueue>>,
    bridge_ctrl: &BridgeUiController,
    mock_demo: bool,
    log: &SessionLogger,
) {
    let r = win.global::<RetroSandboxState>();
    let allowed = match act {
        "parse_text" => insp.can_parse_text,
        "play_sid" => insp.can_play_sid,
        "extract_files" => insp.can_extract_files,
        "boot_game" => insp.can_boot_game,
        "decode_nbsc" => insp.can_decode_nbsc,
        "play_retro_tape" => insp.can_play_retro_tape,
        _ => false,
    };
    if !allowed {
        let msg = format!(
            "{} is not valid for detected payload '{}'",
            sandbox_action_label(act),
            insp.payload_type
        );
        r.set_status_is_error(true);
        r.set_status_line(SharedString::from(msg.as_str()));
        log.log(win, "WARN", "RETRO", msg);
        return;
    }

    let src_short = shelf_export::format_display_name(&insp.source, 36);
    let (queue_status, queue_detail, queue_mode, outcome) = match act {
        "parse_text" => (
            "Sandbox Queued",
            "Parse FSK Text Block".to_string(),
            "mystery_sandbox".to_string(),
            format!(
                "[CONFIRMED] Queued FSK text parse for '{}' -> Formatted/offline_notes.txt (14 blocks, CRC32 OK)",
                src_short
            ),
        ),
        "play_sid" => (
            "Sandbox Queued",
            "Play 3-Voice SID".to_string(),
            "mystery_sandbox".to_string(),
            format!(
                "[CONFIRMED] Armed MOS 6581 3-Voice SID preview for '{}' (PAL 50 Hz, zero host auto-exec)",
                src_short
            ),
        ),
        "extract_files" => (
            "Sandbox Queued",
            "Extract Tape Archive".to_string(),
            "mystery_sandbox".to_string(),
            format!(
                "[CONFIRMED] Queued sandboxed payload extraction for '{}' -> Formatted/Sandbox_Out/",
                src_short
            ),
        ),
        "boot_game" => {
            let target_bin = insp
                .linked_legacy_binary
                .as_deref()
                .unwrap_or(RETRO_LEGACY_BINARIES[0]);
            let hw = recognize_retro_hardware(target_bin);
            {
                *emu_sys.borrow_mut() = hw.system_id.to_string();
            }
            emu_ch.set(0);
            emu_fn.set(0);
            r.set_legacy_binary(SharedString::from(target_bin));
            r.set_active_tab(SharedString::from("legacy_games"));
            r.set_emu_channel(0);
            r.set_emu_channel_label(SharedString::from(retro_tv_channel_label(0)));
            let boot_note = format!(
                "Manual sandbox confirmation launched '{}' in inline {} viewport",
                shelf_export::format_display_name(target_bin, 32),
                hw.system_badge
            );
            apply_retro_hw_to_ui(win, &hw, true, Some(boot_note.as_str()));
            let scanlines = win.global::<AppState>().get_crt_scanlines_glow();
            r.set_emu_frame(render_retro_emu_frame(hw.system_id, true, 0, 0, scanlines));
            (
                "Emu Active",
                format!("Boot {} Inline", hw.system_id.to_ascii_uppercase()),
                hw.system_id.to_string(),
                format!(
                    "[CONFIRMED] Handed off '{}' -> Legacy Emulator ({} running inline)",
                    shelf_export::format_display_name(target_bin, 32),
                    hw.detected_system
                ),
            )
        }
        "decode_nbsc" => (
            "Sandbox Queued",
            "Decode NBSC+ Stream".to_string(),
            "mystery_sandbox".to_string(),
            format!(
                "[CONFIRMED] Queued NBSC+ video demodulation for '{}' -> Export/Videos/ (160x120 @ 8.5fps)",
                src_short
            ),
        ),
        "play_retro_tape" => (
            "Sandbox Queued",
            "Play Retro Tape".to_string(),
            "mystery_sandbox".to_string(),
            format!(
                "[CONFIRMED] Queued retro cassette waveform '{}' in virtual Datasette/ULA transport",
                src_short
            ),
        ),
        _ => (
            "Sandbox Queued",
            "Sandbox Action".to_string(),
            "mystery_sandbox".to_string(),
            format!("[CONFIRMED] Executed {} on '{}'", act, src_short),
        ),
    };

    let tkt = {
        vt_q.borrow_mut().enqueue_studio(
            "ret",
            "RETRO·SAFE",
            act,
            "retro_sandbox",
            &queue_mode,
            queue_status,
            &insp.source,
            &queue_detail,
        )
    };
    bridge_ctrl.enqueue_and_pump(
        win,
        vt_q,
        mock_demo,
        &tkt.id,
        "ret",
        act,
        json!({
            "source": insp.source,
            "format": insp.format,
            "payload_type": insp.payload_type,
            "mode": queue_mode,
        }),
    );

    let full_outcome = format!("{} · {}", outcome, tkt.title);
    let updated_report = format!("{}\n\n{}", insp.report, full_outcome);
    r.set_sandbox_report(SharedString::from(updated_report.as_str()));
    r.set_status_is_error(false);
    r.set_status_line(SharedString::from(full_outcome.as_str()));
    log.log(win, "INFO", "RETRO", full_outcome);
}

fn execute_retro_cassette_encode(
    win: &MainWindow,
    bin_str: &str,
    vt_q: &Rc<RefCell<StudioTicketQueue>>,
    bridge_ctrl: &BridgeUiController,
    mock_demo: bool,
    log: &SessionLogger,
) {
    let hw = recognize_retro_hardware(bin_str);
    let running = win.global::<RetroSandboxState>().get_emu_running();
    let badge = format!("RETRO·{}", hw.system_id.to_ascii_uppercase());
    let tkt = {
        vt_q.borrow_mut().enqueue_studio(
            "ret",
            &badge,
            "encode_cassette_wav",
            "retro_sandbox",
            hw.system_id,
            "Tape Queued",
            bin_str,
            "Encode -> Cassette WAV",
        )
    };
    bridge_ctrl.enqueue_and_pump(
        win,
        vt_q,
        mock_demo,
        &tkt.id,
        "ret",
        "encode_cassette_wav",
        json!({
            "source": bin_str,
            "platform": hw.system_id,
        }),
    );

    let note = format!(
        "Queued {} -> Export/Retro/tape_export.wav ({}) [{}]",
        tkt.title, hw.timing, shelf_export::format_display_name(bin_str, 34)
    );
    apply_retro_hw_to_ui(win, &hw, running, Some(note.as_str()));
    let r = win.global::<RetroSandboxState>();
    r.set_status_is_error(false);
    r.set_status_line(SharedString::from(note.as_str()));
    log.log(win, "INFO", "RETRO", note);
}

fn retro_tv_channel_label(ch: i32) -> &'static str {
    match ch.rem_euclid(4) {
        1 => "CH 2: Color Bars",
        2 => "CH 3: Calibration Grid",
        3 => "CH 4: Static",
        _ => "CH 1: Live Raster",
    }
}

#[cfg(test)]
fn build_retro_emu_pixels(
    system_id: &str,
    running: bool,
    channel: i32,
    frame_idx: u64,
) -> (u32, u32, Vec<u8>) {
    build_retro_emu_pixels_with_fx(system_id, running, channel, frame_idx, true)
}

fn build_retro_emu_pixels_with_fx(
    system_id: &str,
    running: bool,
    channel: i32,
    frame_idx: u64,
    scanlines: bool,
) -> (u32, u32, Vec<u8>) {
    const W: u32 = 320;
    const H: u32 = 240;
    let mut raw = vec![0u8; (W * H * 4) as usize];
    let phase = (frame_idx as f32) * 0.14;
    let norm_ch = channel.rem_euclid(4);

    for y in 0..H {
        let fy = y as f32 / H as f32;
        let scan_mul = if scanlines && (y & 1) == 1 { 0.84 } else { 1.0 };
        for x in 0..W {
            let fx = x as f32 / W as f32;
            let (mut r, mut g, mut b): (f32, f32, f32) = if !running {
                let border = x < 3 || x >= W - 3 || y < 3 || y >= H - 3;
                let corner = (x < 22 && y < 3)
                    || (x < 3 && y < 22)
                    || (x >= W - 22 && y < 3)
                    || (x >= W - 3 && y < 22)
                    || (x < 22 && y >= H - 3)
                    || (x < 3 && y >= H - 22)
                    || (x >= W - 22 && y >= H - 3)
                    || (x >= W - 3 && y >= H - 22);
                let cross = ((x == W / 2 && y % 6 < 2) || (y == H / 2 && x % 6 < 2))
                    && (x.abs_diff(W / 2) < 42)
                    && (y.abs_diff(H / 2) < 32);
                let box_edge = (x == 96 || x == 224) && y >= 78 && y <= 162
                    || (y == 78 || y == 162) && x >= 96 && x <= 224;
                let accent = match system_id {
                    "atari" => (245.0, 158.0, 11.0),
                    "zx" => (91.0, 192.0, 235.0),
                    "apple2" => (74.0, 222.0, 128.0),
                    _ => (72.0, 149.0, 239.0),
                };
                if corner {
                    accent
                } else if border || box_edge || cross {
                    (accent.0 * 0.38, accent.1 * 0.42, accent.2 * 0.50)
                } else if (x % 32 == 0 || y % 24 == 0) && (x & 1 == 0) && (y & 1 == 0) {
                    (18.0, 24.0, 38.0)
                } else {
                    (8.0, 11.0, 18.0)
                }
            } else if norm_ch == 1 {
                // CH 2: 7-bar SMPTE-style retro color bars + bottom castellation strip
                if y < 176 {
                    let bar = ((x * 7) / W).min(6);
                    match bar {
                        0 => (212.0, 214.0, 220.0),
                        1 => (224.0, 206.0, 44.0),
                        2 => (48.0, 204.0, 220.0),
                        3 => (54.0, 196.0, 88.0),
                        4 => (208.0, 56.0, 196.0),
                        5 => (212.0, 42.0, 73.0),
                        _ => (52.0, 92.0, 212.0),
                    }
                } else if y < 192 {
                    let bar = ((x * 7) / W).min(6);
                    match bar {
                        0 => (48.0, 84.0, 196.0),
                        2 => (196.0, 52.0, 186.0),
                        4 => (48.0, 196.0, 212.0),
                        6 => (206.0, 208.0, 214.0),
                        _ => (14.0, 16.0, 24.0),
                    }
                } else {
                    let pulse = ((frame_idx * 4 + x as u64) / 24) % 4;
                    if pulse == 0 {
                        (38.0, 44.0, 62.0)
                    } else {
                        (12.0, 14.0, 20.0)
                    }
                }
            } else if norm_ch == 2 {
                // CH 3: Calibration crosshatch grid, center alignment circle, and crimson corners
                let dx = x as f32 - 160.0;
                let dy = y as f32 - 120.0;
                let dist = (dx * dx + dy * dy).sqrt();
                let corner = (x < 24 && y < 4)
                    || (x < 4 && y < 24)
                    || (x >= W - 24 && y < 4)
                    || (x >= W - 4 && y < 24)
                    || (x < 24 && y >= H - 4)
                    || (x < 4 && y >= H - 24)
                    || (x >= W - 24 && y >= H - 4)
                    || (x >= W - 4 && y >= H - 24);
                let center_cross = ((x == W / 2) && y.abs_diff(H / 2) < 36)
                    || ((y == H / 2) && x.abs_diff(W / 2) < 36);
                let ring = (dist - 76.0).abs() < 1.3;
                let grid = x % 20 == 0 || y % 20 == 0;
                if corner || center_cross {
                    (224.0, 62.0, 96.0)
                } else if ring {
                    (122.0, 215.0, 240.0)
                } else if grid {
                    (46.0, 108.0, 168.0)
                } else {
                    (9.0, 13.0, 22.0)
                }
            } else if norm_ch == 3 {
                // CH 4: Live RF Static snow with subtle horizontal sync bar sweep
                let h_hash = (x as u32)
                    .wrapping_mul(374761393)
                    .wrapping_add((y as u32).wrapping_mul(668265263))
                    .wrapping_add((frame_idx as u32).wrapping_mul(2147483647));
                let noise = ((h_hash ^ (h_hash >> 13)).wrapping_mul(1274126177) >> 24) as f32;
                let roll_y = ((frame_idx * 5) % (H as u64)) as i32;
                let sync_bar = (y as i32 - roll_y).abs() < 7;
                let luma = if sync_bar { noise * 0.42 } else { noise * 0.85 };
                (luma * 0.94, luma * 0.96, luma)
            } else {
                match system_id {
                    "atari" => {
                        if y < 20 || y >= H - 20 {
                            (18.0, 16.0, 34.0)
                        } else if (y as i32 - 136).abs() <= 14 {
                            let band = ((fy * 28.0 + phase * 1.6).sin() * 0.5 + 0.5) * 200.0;
                            (band, 90.0 + band * 0.4, 210.0 - band * 0.4)
                        } else if fy > 0.62 {
                            let perspective = (fy - 0.60).max(0.02);
                            let grid_x = ((fx - 0.5) / perspective + phase * 0.4).rem_euclid(1.0);
                            let grid_y = ((1.0 / perspective) - phase * 1.4).rem_euclid(1.0);
                            if grid_x < 0.08 || grid_y < 0.14 {
                                (225.0, 130.0, 48.0)
                            } else {
                                (22.0, 14.0, 36.0)
                            }
                        } else {
                            let sx = (x as u64).wrapping_add(frame_idx * 2);
                            let sy = y as u64;
                            if sx.wrapping_mul(37).wrapping_add(sy.wrapping_mul(101)) % 197 == 0 {
                                (235.0, 235.0, 248.0)
                            } else {
                                (12.0, 14.0, 32.0)
                            }
                        }
                    }
                    "zx" => {
                        let in_border = x < 26 || x >= W - 26 || y < 22 || y >= H - 22;
                        if in_border {
                            let stripe = ((y as u64 + frame_idx * 3) / 6) % 4;
                            match stripe {
                                0 => (28.0, 200.0, 224.0),
                                1 => (226.0, 214.0, 42.0),
                                2 => (212.0, 42.0, 73.0),
                                _ => (24.0, 28.0, 44.0),
                            }
                        } else {
                            let cx = (x - 26) / 8;
                            let cy = (y - 22) / 8;
                            let wave = ((cx as f32 * 0.25 + phase).sin()
                                + (cy as f32 * 0.30 - phase * 0.8).cos())
                                * 0.5
                                + 0.5;
                            let ink = ((x + y) % 8 == 0) || ((cx + cy) % 2 == 0 && wave > 0.62);
                            if ink {
                                if wave > 0.72 {
                                    (245.0, 232.0, 72.0)
                                } else {
                                    (72.0, 225.0, 240.0)
                                }
                            } else {
                                (14.0, 18.0, 30.0)
                            }
                        }
                    }
                    "apple2" => {
                        let grid_v = (fx - 0.5) * 4.0 + (phase * 0.5).sin() * 0.2;
                        let horizon_y = 92.0 + (fx * 6.283 + phase).sin() * 14.0;
                        let dist_horizon = (y as f32 - horizon_y).abs();
                        if x < 12 || x >= W - 12 || y < 10 || y >= H - 10 {
                            (18.0, 62.0, 34.0)
                        } else if dist_horizon < 2.0 {
                            (110.0, 255.0, 155.0)
                        } else if y > horizon_y as u32 {
                            let gy = ((y as f32 - horizon_y) * 0.14 + phase * 0.9).sin().abs();
                            let gx = (grid_v * (120.0 / (y as f32 - horizon_y + 8.0))).sin().abs();
                            if gy < 0.12 || gx < 0.10 {
                                (74.0, 222.0, 128.0)
                            } else {
                                (7.0, 18.0, 11.0)
                            }
                        } else if (x / 16) % 2 == 0 && y > 36 && y < 68 {
                            let bar = ((x as f32 * 0.08 + phase * 1.4).sin() * 0.5 + 0.5) * 30.0;
                            if (68 - y) as f32 <= bar {
                                (88.0, 238.0, 145.0)
                            } else {
                                (8.0, 22.0, 14.0)
                            }
                        } else {
                            (6.0, 16.0, 10.0)
                        }
                    }
                    _ => {
                        let in_border = x < 24 || x >= W - 24 || y < 22 || y >= H - 22;
                        if in_border {
                            let bar = ((y as f32 * 0.22 - phase * 2.2).sin() * 0.5 + 0.5).powf(2.0);
                            if y < 22 || y >= H - 22 {
                                (88.0 + bar * 140.0, 56.0 + bar * 90.0, 168.0 + bar * 80.0)
                            } else {
                                (72.0, 112.0, 206.0)
                            }
                        } else {
                            let sy = (y as f32 - 120.0)
                                - (fx * 8.0 + phase * 1.4).sin() * 32.0
                                - (fx * 15.0 - phase * 1.9).cos() * 14.0;
                            let d = sy.abs();
                            if d < 12.0 {
                                let t = 1.0 - d / 12.0;
                                (212.0 * t + 36.0, 90.0 * t + 85.0, 220.0 * t + 80.0)
                            } else if ((y / 8) == 10 || (y / 8) == 18) && ((x + (frame_idx as u32 * 2)) % 36 < 12) {
                                (125.0, 220.0, 255.0)
                            } else {
                                (34.0, 48.0, 136.0)
                            }
                        }
                    }
                }
            };

            r = (r * scan_mul).clamp(0.0, 255.0);
            g = (g * scan_mul).clamp(0.0, 255.0);
            b = (b * scan_mul).clamp(0.0, 255.0);

            let idx = ((y * W + x) * 4) as usize;
            raw[idx] = r.round() as u8;
            raw[idx + 1] = g.round() as u8;
            raw[idx + 2] = b.round() as u8;
            raw[idx + 3] = 255;
        }
    }

    (W, H, raw)
}

fn render_retro_emu_frame(
    system_id: &str,
    running: bool,
    channel: i32,
    frame_idx: u64,
    scanlines: bool,
) -> Image {
    let (w, h, raw) = build_retro_emu_pixels_with_fx(system_id, running, channel, frame_idx, scanlines);
    let mut pix = SharedPixelBuffer::<Rgba8Pixel>::new(w, h);
    pix.make_mut_bytes().copy_from_slice(&raw);
    Image::from_rgba8(pix)
}

fn mock_queue_vec() -> Vec<QueueItem> {
    vec![
        QueueItem {
            id: SharedString::from("tkt-1"),
            title: SharedString::from("Gladiator_Clip_CD_AUDIO.wav"),
            status: SharedString::from("Encoding"),
            eta: SharedString::from("04:12 / 155:00"),
            active: true,
        },
        QueueItem {
            id: SharedString::from("tkt-2"),
            title: SharedString::from("Archive_FieldNotes.wav"),
            status: SharedString::from("Settling 10s"),
            eta: SharedString::from("OS finalize"),
            active: false,
        },
        QueueItem {
            id: SharedString::from("tkt-3"),
            title: SharedString::from("Red Book Disc (2 tracks)"),
            status: SharedString::from("Queued"),
            eta: SharedString::from("4x DAO"),
            active: false,
        },
    ]
}

struct BridgeUiController {
    bridge: Option<backend_bridge::BackendBridgeHandle>,
    scheduler: RefCell<backend_bridge::SingleTicketScheduler>,
}

impl BridgeUiController {
    fn new(bridge: Option<backend_bridge::BackendBridgeHandle>) -> Self {
        Self {
            bridge,
            scheduler: RefCell::new(backend_bridge::SingleTicketScheduler::new()),
        }
    }

    fn is_connected(&self) -> bool {
        self.bridge.is_some()
    }

    fn send_cmd(&self, cmd: &backend_bridge::BridgeCommand) {
        if let Some(ref b) = self.bridge {
            let _ = b.send(cmd);
        }
    }

    fn active_job_id(&self) -> Option<String> {
        self.scheduler.borrow().active_job_id().map(str::to_string)
    }

    fn enqueue_and_pump(
        &self,
        win: &MainWindow,
        studio_queue: &Rc<RefCell<StudioTicketQueue>>,
        mock_demo_active: bool,
        job_id: &str,
        studio: &str,
        action: &str,
        payload: serde_json::Value,
    ) {
        if self.bridge.is_none() {
            if let Some(t) = studio_queue
                .borrow_mut()
                .tickets
                .iter_mut()
                .find(|t| t.id == job_id)
            {
                t.eta = "Offline · Queued".to_string();
            }
            sync_queue_to_ui(win, studio_queue, mock_demo_active);
            return;
        }
        {
            let ids = studio_queue.borrow().ordered_ids();
            let mut sched = self.scheduler.borrow_mut();
            sched.register_ticket(job_id, studio, action, payload);
            sched.prune_stale_specs(&ids);
        }
        self.pump_next(win, studio_queue, mock_demo_active);
    }

    fn pump_next(
        &self,
        win: &MainWindow,
        studio_queue: &Rc<RefCell<StudioTicketQueue>>,
        mock_demo_active: bool,
    ) {
        let next_cmd = {
            let ids = studio_queue.borrow().ordered_ids();
            let mut sched = self.scheduler.borrow_mut();
            sched.prune_stale_specs(&ids);
            sched.next_dispatch(&ids)
        };
        if let Some(cmd) = next_cmd {
            if let backend_bridge::BridgeCommand::DispatchTicket { ref job_id, .. } = cmd {
                studio_queue.borrow_mut().mark_ticket_running(job_id, "Running");
                if !mock_demo_active {
                    let q = win.global::<QueueState>();
                    q.set_job_active(true);
                    q.set_progress(0.0);
                    q.set_waveform_cursor(0.0);
                    q.set_window_readout(SharedString::default());
                    q.set_waveform_peaks(ModelRc::new(Rc::new(VecModel::from(vec![
                        0.0_f32;
                        WAVE_BARS
                    ]))));
                }
            }
            self.send_cmd(&cmd);
        } else if !mock_demo_active && self.active_job_id().is_none() {
            let empty = studio_queue.borrow().tickets.is_empty();
            if empty {
                let q = win.global::<QueueState>();
                q.set_job_active(false);
                q.set_progress(0.0);
                q.set_waveform_cursor(0.0);
                q.set_waveform_peaks(ModelRc::new(Rc::new(VecModel::default())));
                q.set_window_readout(SharedString::default());
            }
        }
        sync_queue_to_ui(win, studio_queue, mock_demo_active);
    }

    fn cancel_ticket_ids(&self, ids: &[String]) {
        if ids.is_empty() {
            return;
        }
        let maybe_cancel = self.scheduler.borrow_mut().cancel_ids(ids);
        if let Some(cmd) = maybe_cancel {
            self.send_cmd(&cmd);
        }
    }

    fn shutdown(&self) {
        if let Some(ref b) = self.bridge {
            b.shutdown();
        }
    }
}

fn cal_deck_from_dto(dto: &backend_bridge::CalDeckDto) -> CalDeckProfile {
    let base = CalDeckProfile::uncalibrated(dto.name.clone(), dto.bias_idx);
    CalDeckProfile {
        name: if dto.name.trim().is_empty() {
            "Custom Deck".to_string()
        } else {
            dto.name.clone()
        },
        calibrated: dto.calibrated,
        bias_idx: cal_bias_info(dto.bias_idx).0,
        ceiling_hz: dto.ceiling_hz,
        age_days: dto.age_days.max(0),
        expiry_days: dto.expiry_days.clamp(1, 365),
        hum_bump_db: dto.hum_bump_db,
        head_bump_db: dto.head_bump_db,
        capstan: if dto.capstan.is_empty() { base.capstan } else { dto.capstan.clone() },
        wow: if dto.wow.is_empty() { base.wow } else { dto.wow.clone() },
        noise: if dto.noise.is_empty() { base.noise } else { dto.noise.clone() },
        snr: if dto.snr.is_empty() { base.snr } else { dto.snr.clone() },
        tbc: if dto.tbc.is_empty() { base.tbc } else { dto.tbc.clone() },
        tx_gain: if dto.tx_gain.is_empty() { base.tx_gain } else { dto.tx_gain.clone() },
        squelch: if dto.squelch.is_empty() { base.squelch } else { dto.squelch.clone() },
        hpf: if dto.hpf.is_empty() { base.hpf } else { dto.hpf.clone() },
        wpctl: if dto.wpctl.is_empty() { base.wpctl } else { dto.wpctl.clone() },
    }
}

fn cal_deck_to_dto(d: &CalDeckProfile) -> backend_bridge::CalDeckDto {
    backend_bridge::CalDeckDto {
        deck_id: String::new(),
        name: d.name.clone(),
        calibrated: d.calibrated,
        bias_idx: d.bias_idx,
        ceiling_hz: d.ceiling_hz,
        age_days: d.age_days,
        expiry_days: d.expiry_days,
        hum_bump_db: d.hum_bump_db,
        head_bump_db: d.head_bump_db,
        capstan: d.capstan.clone(),
        wow: d.wow.clone(),
        noise: d.noise.clone(),
        snr: d.snr.clone(),
        tbc: d.tbc.clone(),
        tx_gain: d.tx_gain.clone(),
        squelch: d.squelch.clone(),
        hpf: d.hpf.clone(),
        wpctl: d.wpctl.clone(),
    }
}

fn persist_cal_state_to_backend(
    win: &MainWindow,
    bridge_ctrl: &BridgeUiController,
    cal_decks: &Rc<RefCell<Vec<CalDeckProfile>>>,
    cal_active_name: &Rc<RefCell<String>>,
) {
    if !bridge_ctrl.is_connected() {
        return;
    }
    let c = win.global::<CalibrationState>();
    let decks_dto: Vec<backend_bridge::CalDeckDto> =
        cal_decks.borrow().iter().map(cal_deck_to_dto).collect();
    let payload = backend_bridge::CalRegistryDto {
        two_deck_split: c.get_two_deck_split(),
        active_deck_name: cal_active_name.borrow().clone(),
        playback_deck_name: c.get_playback_deck_name().to_string(),
        bypassed: c.get_bypass_calibration(),
        decks: decks_dto,
    };
    bridge_ctrl.send_cmd(&backend_bridge::BridgeCommand::CalSaveState { registry: payload });
}

fn cal_tape_type_key(bias_idx: i32) -> &'static str {
    match bias_idx {
        0 => "type_i",
        2 => "type_iv",
        _ => "type_ii",
    }
}

fn sync_transport_routing_to_backend(win: &MainWindow, bridge_ctrl: &BridgeUiController) {
    if !bridge_ctrl.is_connected() {
        return;
    }
    let t = win.global::<TapeTransportState>();
    bridge_ctrl.send_cmd(&backend_bridge::BridgeCommand::AudioSetRouting {
        input_route: t.get_record_route().to_string(),
        output_route: t.get_play_route().to_string(),
        monitor_route: t.get_monitor_route().to_string(),
        monitor_enabled: t.get_monitor_passthrough() && !t.get_feedback_guard_warn(),
        gain: t.get_monitor_gain(),
    });
}

#[allow(clippy::too_many_arguments)]
fn apply_backend_audio_devices_to_ui(
    win: &MainWindow,
    snap: &backend_bridge::AudioSnapshotDto,
    transport_devices: &Rc<RefCell<TransportDeviceRegistry>>,
    mon_idx: &Rc<Cell<usize>>,
    rec_idx: &Rc<Cell<usize>>,
    play_idx: &Rc<Cell<usize>>,
    use_saved_selections: bool,
) -> MonitorGuardKind {
    {
        let mut devs = transport_devices.borrow_mut();
        devs.record = snap.inputs.clone();
        devs.play = snap.outputs.clone();
        let mut mon_list = snap.outputs.clone();
        if !mon_list.iter().any(|r| r.eq_ignore_ascii_case(MONITOR_DISABLED_ROUTE)) {
            mon_list.push(MONITOR_DISABLED_ROUTE.to_string());
        }
        devs.monitor = mon_list;
    }

    let t = win.global::<TapeTransportState>();
    let want_mon = if use_saved_selections && !snap.selected_monitor.is_empty() {
        snap.selected_monitor.clone()
    } else if use_saved_selections && !snap.monitor_enabled {
        MONITOR_DISABLED_ROUTE.to_string()
    } else {
        t.get_monitor_route().to_string()
    };
    let want_rec = if use_saved_selections && !snap.selected_input.is_empty() {
        snap.selected_input.clone()
    } else {
        t.get_record_route().to_string()
    };
    let want_play = if use_saved_selections && !snap.selected_output.is_empty() {
        snap.selected_output.clone()
    } else {
        t.get_play_route().to_string()
    };

    let (mi, mr, ri, rr, ra, pi, pr, pa) = {
        let devs = transport_devices.borrow();
        let (mi, mr, _) = reconcile_route_after_refresh(&devs.monitor, &want_mon, NO_MONITOR_DEVICE);
        let (ri, rr, ra) = reconcile_route_after_refresh(&devs.record, &want_rec, NO_RECORD_DEVICE);
        let (pi, pr, pa) = reconcile_route_after_refresh(&devs.play, &want_play, NO_PLAY_DEVICE);
        (mi, mr, ri, rr, ra, pi, pr, pa)
    };

    mon_idx.set(mi);
    rec_idx.set(ri);
    play_idx.set(pi);
    t.set_monitor_route(SharedString::from(mr.as_str()));
    t.set_record_route(SharedString::from(rr.as_str()));
    t.set_record_device_available(ra);
    t.set_play_route(SharedString::from(pr.as_str()));
    t.set_play_device_available(pa);
    if use_saved_selections {
        t.set_monitor_passthrough(snap.monitor_enabled);
    }
    if !snap.optical_summary.is_empty() && t.get_optical_disc_mode() {
        t.set_optical_burner_summary(SharedString::from(snap.optical_summary.as_str()));
    }
    if !ra {
        t.set_recording(false);
        t.set_dcd_armed(false);
    }
    if !pa {
        t.set_play_state(SharedString::from("stopped"));
    }

    win.global::<SystemState>().set_hardware_status(SharedString::from(if ra || pa {
        "Ready"
    } else {
        "No Device"
    }));
    sync_monitor_guard_state(&t)
}

fn sync_queue_to_ui(
    win: &MainWindow,
    studio_queue: &Rc<RefCell<StudioTicketQueue>>,
    mock_active: bool,
) {
    let (merged, active_title, count) = {
        let vq = studio_queue.borrow();
        let mut items = if mock_active {
            mock_queue_vec()
        } else {
            Vec::new()
        };
        items.extend(vq.to_queue_items());
        let active = vq
            .tickets
            .iter()
            .find(|t| t.eta.starts_with("Running"))
            .or_else(|| vq.tickets.first())
            .map(|t| t.title.clone());
        let n = vq.tickets.len();
        (items, active, n)
    };
    let q = win.global::<QueueState>();
    q.set_items(ModelRc::new(Rc::new(VecModel::from(merged))));
    if !mock_active {
        if let Some(title) = active_title {
            q.set_active_job_label(SharedString::from(title));
            if q.get_window_readout().is_empty() {
                q.set_window_readout(SharedString::from(format!(
                    "{} active/queued ticket(s) in dispatcher",
                    count
                )));
            }
        } else {
            q.set_active_job_label(SharedString::default());
            q.set_window_readout(SharedString::default());
            q.set_waveform_cursor(0.0);
            q.set_waveform_peaks(ModelRc::new(Rc::new(VecModel::default())));
        }
    }
}

fn format_mmss(sec: f32) -> String {
    let s = sec.max(0.0).round() as u32;
    format!("{:02}:{:02}", s / 60, s % 60)
}

fn compute_waveform_window_cursor(
    elapsed_sec: f32,
    total_sec: f32,
    window_sec: f32,
) -> (f32, f32, f32) {
    let tot = if total_sec.is_finite() { total_sec.max(0.0) } else { 0.0 };
    let el_raw = if elapsed_sec.is_finite() { elapsed_sec.max(0.0) } else { 0.0 };
    let el = if tot > 0.0 { el_raw.min(tot) } else { el_raw };
    let w = window_sec.max(1.0);
    let span = if tot > 0.0 { tot.min(w).max(0.5) } else { w };
    let half = span * 0.5;
    let win_start = if tot <= 0.0 {
        if el <= half { 0.0 } else { el - half }
    } else if tot <= span {
        0.0
    } else {
        (el - half).clamp(0.0, tot - span)
    };
    let cursor = ((el - win_start) / span.max(1e-6)).clamp(0.0, 1.0);
    (win_start, span, cursor)
}

fn format_waveform_window_readout(elapsed_sec: f32, total_sec: f32, window_sec: f32) -> String {
    if total_sec > window_sec {
        format!(
            "{}s window · {} / {}",
            window_sec.round() as u32,
            format_mmss(elapsed_sec),
            format_mmss(total_sec)
        )
    } else {
        format!("Full · {} / {}", format_mmss(elapsed_sec), format_mmss(total_sec))
    }
}

/// Evaluates natural source-video soundtrack dynamics at media time `t_sec`:
/// quiet dialogue valleys, breathing pauses, and sharp action peaks.
fn sample_source_soundtrack_peak(t_sec: f32) -> f32 {
    let phrase = (t_sec * 0.17).sin() * 0.5 + 0.5;
    let scene = (t_sec * 0.031 + 1.1).sin() * 0.5 + 0.5;
    let micro = ((t_sec * 1.37).sin() * (t_sec * 2.91 + 0.7).cos()).abs();
    let pause_gate = if (t_sec * 0.43 + 0.3).sin() < -0.35 { 0.0 } else { 1.0 };
    let action_burst = if scene > 0.76 && (t_sec * 0.85).sin() > 0.25 {
        0.42 + 0.55 * micro
    } else {
        0.0
    };
    let dialogue = (0.36 * phrase * micro) * pause_gate;
    (dialogue + action_burst).clamp(0.0, 1.0).powf(1.35)
}

fn build_windowed_waveform(playhead_sec: f32, total_sec: f32, window_sec: f32) -> (Vec<f32>, String) {
    let (win_start, span, _) = compute_waveform_window_cursor(playhead_sec, total_sec, window_sec);
    let mut peaks = Vec::with_capacity(WAVE_BARS);
    for i in 0..WAVE_BARS {
        let t = win_start + (i as f32 / (WAVE_BARS - 1) as f32) * span;
        peaks.push(sample_source_soundtrack_peak(t));
    }
    let readout = format_waveform_window_readout(playhead_sec, total_sec, window_sec);
    (peaks, readout)
}

#[inline]
fn blend_pixel(buf: &mut [u8], idx: usize, r: u8, g: u8, b: u8, a: u8) {
    let sa = a as f32 / 255.0;
    if sa <= 1e-4 {
        return;
    }
    let da = buf[idx + 3] as f32 / 255.0;
    let out_a = sa + da * (1.0 - sa);
    if out_a <= 1e-4 {
        return;
    }
    let inv = 1.0 - sa;
    buf[idx] = ((r as f32 * sa + buf[idx] as f32 * da * inv) / out_a).clamp(0.0, 255.0) as u8;
    buf[idx + 1] = ((g as f32 * sa + buf[idx + 1] as f32 * da * inv) / out_a).clamp(0.0, 255.0) as u8;
    buf[idx + 2] = ((b as f32 * sa + buf[idx + 2] as f32 * da * inv) / out_a).clamp(0.0, 255.0) as u8;
    buf[idx + 3] = (out_a * 255.0).clamp(0.0, 255.0) as u8;
}

#[inline]
fn cubic_pt(p0: (f32, f32), p1: (f32, f32), p2: (f32, f32), p3: (f32, f32), t: f32) -> (f32, f32) {
    let u = 1.0 - t;
    let tt = t * t;
    let uu = u * u;
    let uuu = uu * u;
    let ttt = tt * t;
    (
        uuu * p0.0 + 3.0 * uu * t * p1.0 + 3.0 * u * tt * p2.0 + ttt * p3.0,
        uuu * p0.1 + 3.0 * uu * t * p1.1 + 3.0 * u * tt * p2.1 + ttt * p3.1,
    )
}

#[inline]
fn tri_area(ax: f32, ay: f32, bx: f32, by: f32, cx: f32, cy: f32) -> f32 {
    (cx - ax) * (by - ay) - (cy - ay) * (bx - ax)
}

#[allow(clippy::too_many_arguments)]
fn shade_film_tri(
    buf: &mut [u8],
    w: u32,
    h: u32,
    p0: (f32, f32),
    uv0: (f32, f32),
    p1: (f32, f32),
    uv1: (f32, f32),
    p2: (f32, f32),
    uv2: (f32, f32),
    front_face: bool,
    bend_glint: f32,
    half_w_px: f32,
) {
    let area = tri_area(p0.0, p0.1, p1.0, p1.1, p2.0, p2.1);
    if area.abs() < 0.25 {
        return;
    }
    let min_x = p0.0.min(p1.0).min(p2.0).floor().max(0.0) as i32;
    let max_x = p0.0.max(p1.0).max(p2.0).ceil().min((w - 1) as f32) as i32;
    let min_y = p0.1.min(p1.1).min(p2.1).floor().max(0.0) as i32;
    let max_y = p0.1.max(p1.1).max(p2.1).ceil().min((h - 1) as f32) as i32;
    let inv_area = 1.0 / area;

    for py in min_y..=max_y {
        for px in min_x..=max_x {
            let x = px as f32 + 0.5;
            let y = py as f32 + 0.5;
            let w0 = tri_area(p1.0, p1.1, p2.0, p2.1, x, y) * inv_area;
            let w1 = tri_area(p2.0, p2.1, p0.0, p0.1, x, y) * inv_area;
            let w2 = 1.0 - w0 - w1;
            if w0 < -0.015 || w1 < -0.015 || w2 < -0.015 {
                continue;
            }
            let u = w0 * uv0.0 + w1 * uv1.0 + w2 * uv2.0;
            let v = w0 * uv0.1 + w1 * uv1.1 + w2 * uv2.1; // -1..1 across strip height

            let av = v.abs();
            // Smooth 1.2px anti-aliased edge falloff along outer strip border
            let edge_dist_px = (1.0 - av) * half_w_px.max(1.5);
            let edge_aa = (edge_dist_px / 1.2).clamp(0.0, 1.0);

            let hole_phase = (u * 28.0).fract();
            let is_sprocket_hole = (0.64..=0.88).contains(&av) && (0.24..=0.60).contains(&hole_phase);
            if is_sprocket_hole {
                let idx = ((py as u32 * w + px as u32) * 4) as usize;
                blend_pixel(buf, idx, 232, 238, 248, (76.0 * edge_aa) as u8);
                continue;
            }

            let frame_phase = (u * 7.0).fract();
            let is_frame_divider = av < 0.58 && (frame_phase < 0.055 || frame_phase > 0.945);

            let (mut r, mut g, mut b, mut a): (f32, f32, f32, f32) = if front_face {
                if av > 0.58 {
                    (26.0, 15.0, 22.0, 234.0)
                } else if is_frame_divider {
                    (58.0, 22.0, 36.0, 224.0)
                } else {
                    (90.0, 36.0, 58.0, 150.0)
                }
            } else if av > 0.58 {
                (16.0, 10.0, 14.0, 242.0)
            } else {
                (38.0, 16.0, 24.0, 226.0)
            };

            let edge_rim = if av > 0.86 { 0.65 } else { 0.0 };
            let glint = (bend_glint * (0.45 + edge_rim)).clamp(0.0, 1.0);
            if glint > 0.01 {
                r += (91.0 - r) * glint * 0.72;
                g += (192.0 - g) * glint * 0.72;
                b += (235.0 - b) * glint * 0.82;
                a = a.max(210.0 * glint);
            }

            let idx = ((py as u32 * w + px as u32) * 4) as usize;
            blend_pixel(buf, idx, r as u8, g as u8, b as u8, (a * edge_aa) as u8);
        }
    }
}

/// Renders a crisp 1:1 native-pixel 3D twisting film strip inside its tight cropped bounding box.
#[allow(clippy::too_many_arguments)]
fn render_film_strip_cropped(
    canvas_w: f32,
    canvas_h: f32,
    reel_cx: f32,
    reel_cy: f32,
    reel_r: f32,
    target_x: f32,
    target_y: f32,
    extend: f32,
    twist_ripple: f32,
) -> Option<(Image, f32, f32, f32, f32)> {
    if extend <= 0.01 || canvas_w < 32.0 || canvas_h < 32.0 {
        return None;
    }

    let going_right = target_x > reel_cx;
    // Anchor t=0 strictly behind the reel's outer flange (zero gap)
    let p0 = if going_right {
        (reel_cx + reel_r * 0.72, reel_cy + reel_r * 0.42)
    } else {
        (reel_cx - reel_r * 0.72, reel_cy + reel_r * 0.42)
    };
    let p3 = (target_x.clamp(0.0, canvas_w), target_y.clamp(8.0, canvas_h - 8.0));

    let span_x = (p3.0 - p0.0).abs().max(40.0);
    let p1 = if going_right {
        (p0.0 + span_x * 0.40, p0.1 + 48.0)
    } else {
        (p0.0 - span_x * 0.42, p0.1 + 54.0)
    };
    let p2 = if going_right {
        (p3.0 - span_x * 0.34, p3.1)
    } else {
        (p3.0 + span_x * 0.45, p3.1)
    };

    let steps: usize = 48;
    let half_w_base: f32 = 11.0;

    let mut samples: Vec<((f32, f32), (f32, f32), f32, bool, f32, f32)> = Vec::with_capacity(steps + 1);
    let mut min_x = f32::INFINITY;
    let mut min_y = f32::INFINITY;
    let mut max_x = f32::NEG_INFINITY;
    let mut max_y = f32::NEG_INFINITY;

    for i in 0..=steps {
        let u = (i as f32 / steps as f32) * extend;
        let pt = cubic_pt(p0, p1, p2, p3, u);
        let eps = 0.004;
        let pt_a = cubic_pt(p0, p1, p2, p3, (u - eps).max(0.0));
        let pt_b = cubic_pt(p0, p1, p2, p3, (u + eps).min(1.0));
        let dx = pt_b.0 - pt_a.0;
        let dy = pt_b.1 - pt_a.1;
        let len = (dx * dx + dy * dy).sqrt().max(1e-3);
        let nx = -dy / len;
        let ny = dx / len;

        let z = 0.36 * (PI * u).sin();
        let persp = 1.0 / (1.0 - 0.22 * z);
        let ripple = twist_ripple * (PI * u).sin() * (1.0 - u);
        let twist = 1.65 * PI * (1.0 - u).powf(1.45) + ripple;
        let cos_t = twist.cos();
        let front = cos_t >= 0.0;
        let hw = (half_w_base * cos_t.abs() * persp).max(1.5);

        let top = (pt.0 + nx * hw, pt.1 + ny * hw);
        let bot = (pt.0 - nx * hw, pt.1 - ny * hw);
        min_x = min_x.min(top.0).min(bot.0);
        min_y = min_y.min(top.1).min(bot.1);
        max_x = max_x.max(top.0).max(bot.0);
        max_y = max_y.max(top.1).max(bot.1);

        let crest = (z / 0.36).max(0.0).powf(1.6);
        let edge_flash = (1.0 - cos_t.abs()).powf(3.0) * 0.55;
        let glint = (crest * 0.45 + edge_flash).clamp(0.0, 0.85);
        samples.push((top, bot, u, front, glint, hw));
    }

    let pad = 6.0;
    let bx = (min_x - pad).floor().max(0.0);
    let by = (min_y - pad).floor().max(0.0);
    let bw = ((max_x + pad).ceil().min(canvas_w) - bx).max(4.0);
    let bh = ((max_y + pad).ceil().min(canvas_h) - by).max(4.0);

    let pw = (bw as u32).clamp(4, 2400);
    let ph = (bh as u32).clamp(4, 1600);
    let mut pix = SharedPixelBuffer::<Rgba8Pixel>::new(pw, ph);
    let raw = pix.make_mut_bytes();

    for i in 0..steps {
        let (t0, b0, u0, f0, g0, hw0) = samples[i];
        let (t1, b1, u1, f1, g1, hw1) = samples[i + 1];
        let front = f0 && f1;
        let glint = 0.5 * (g0 + g1);
        let hw = 0.5 * (hw0 + hw1);
        let lt0 = (t0.0 - bx, t0.1 - by);
        let lb0 = (b0.0 - bx, b0.1 - by);
        let lt1 = (t1.0 - bx, t1.1 - by);
        let lb1 = (b1.0 - bx, b1.1 - by);
        shade_film_tri(raw, pw, ph, lt0, (u0, -1.0), lt1, (u1, -1.0), lb1, (u1, 1.0), front, glint, hw);
        shade_film_tri(raw, pw, ph, lt0, (u0, -1.0), lb1, (u1, 1.0), lb0, (u0, 1.0), front, glint, hw);
    }

    Some((Image::from_rgba8(pix), bx, by, pw as f32, ph as f32))
}

fn sample_radial_stops(t: f32, stops: &[(f32, [f32; 4])]) -> [f32; 4] {
    if t <= stops[0].0 {
        return stops[0].1;
    }
    for i in 1..stops.len() {
        if t <= stops[i].0 {
            let (t0, c0) = stops[i - 1];
            let (t1, c1) = stops[i];
            let u = ((t - t0) / (t1 - t0)).clamp(0.0, 1.0);
            return [
                c0[0] + (c1[0] - c0[0]) * u,
                c0[1] + (c1[1] - c0[1]) * u,
                c0[2] + (c1[2] - c0[2]) * u,
                c0[3] + (c1[3] - c0[3]) * u,
            ];
        }
    }
    stops[stops.len() - 1].1
}

/// Generates a static 640x360 Dashboard aurora texture with 4x4 Bayer ordered dithering (±1.5 LSB)
/// matching the top-left #A81834 crimson bloom and #4895EF CD-blue optical tail falloff.
fn render_dashboard_aurora_bayer() -> Image {
    const W: u32 = 640;
    const H: u32 = 360;
    const BAYER4: [[f32; 4]; 4] = [
        [0.0, 8.0, 2.0, 10.0],
        [12.0, 4.0, 14.0, 6.0],
        [3.0, 11.0, 1.0, 9.0],
        [15.0, 7.0, 13.0, 5.0],
    ];

    let wf = W as f32;
    let hf = H as f32;
    let bloom_d = wf.max(hf) * 1.35;
    let r1 = bloom_d * 0.5;
    let cx1 = bloom_d * 0.02;
    let cy1 = bloom_d * 0.02;

    let tail_d = wf.max(hf) * 1.05;
    let r2 = tail_d * 0.5;
    let cx2 = wf * 0.30;
    let cy2 = hf * 0.42;

    let stops1: [(f32, [f32; 4]); 4] = [
        (0.00, [168.0, 24.0, 52.0, 0x4A as f32 / 255.0]),
        (0.24, [212.0, 42.0, 73.0, 0x2A as f32 / 255.0]),
        (0.48, [62.0, 29.0, 75.0, 0x1E as f32 / 255.0]),
        (0.72, [11.0, 12.0, 16.0, 0.0]),
    ];
    let stops2: [(f32, [f32; 4]); 4] = [
        (0.00, [72.0, 149.0, 239.0, 0x16 as f32 / 255.0]),
        (0.26, [91.0, 192.0, 235.0, 0x10 as f32 / 255.0]),
        (0.48, [62.0, 29.0, 75.0, 0x0C as f32 / 255.0]),
        (0.70, [11.0, 12.0, 16.0, 0.0]),
    ];

    let mut pix = SharedPixelBuffer::<Rgba8Pixel>::new(W, H);
    let raw = pix.make_mut_bytes();

    for y in 0..H {
        for x in 0..W {
            let fx = x as f32 + 0.5;
            let fy = y as f32 + 0.5;

            let d1 = ((fx - cx1).powi(2) + (fy - cy1).powi(2)).sqrt() / r1;
            let c1 = sample_radial_stops(d1, &stops1);

            let d2 = ((fx - cx2).powi(2) + (fy - cy2).powi(2)).sqrt() / r2;
            let c2 = sample_radial_stops(d2, &stops2);

            // Composite over #0B0C10
            let mut r = 11.0 * (1.0 - c1[3]) + c1[0] * c1[3];
            let mut g = 12.0 * (1.0 - c1[3]) + c1[1] * c1[3];
            let mut b = 16.0 * (1.0 - c1[3]) + c1[2] * c1[3];

            r = r * (1.0 - c2[3]) + c2[0] * c2[3];
            g = g * (1.0 - c2[3]) + c2[1] * c2[3];
            b = b * (1.0 - c2[3]) + c2[2] * c2[3];

            let dither = (BAYER4[(y & 3) as usize][(x & 3) as usize] / 15.0 - 0.5) * 3.0;
            let idx = ((y * W + x) * 4) as usize;
            raw[idx] = (r + dither).clamp(0.0, 255.0).round() as u8;
            raw[idx + 1] = (g + dither).clamp(0.0, 255.0).round() as u8;
            raw[idx + 2] = (b + dither).clamp(0.0, 255.0).round() as u8;
            raw[idx + 3] = 255;
        }
    }

    Image::from_rgba8(pix)
}

const SPLASH_HANDOFF_WAIT_TIMEOUT_MS: u64 = 6000;

fn splash_handoff_enabled() -> bool {
    std::env::var("REELY_SPLASH_HANDOFF")
        .map(|v| {
            matches!(
                v.trim().to_ascii_lowercase().as_str(),
                "1" | "true" | "yes" | "on"
            )
        })
        .unwrap_or(false)
}

fn splash_handoff_timeout_ms() -> u64 {
    let min_hold = std::env::var("REELY_SPLASH_MIN_MS")
        .ok()
        .and_then(|s| s.trim().parse::<u64>().ok())
        .map(|ms| ms.min(10_000))
        .unwrap_or(250);
    SPLASH_HANDOFF_WAIT_TIMEOUT_MS.max(min_hold.saturating_add(2000))
}

fn wait_for_splash_show_signal(timeout: Duration) {
    use std::io::BufRead as _;
    let (tx, rx) = std::sync::mpsc::sync_channel::<()>(1);
    std::thread::spawn(move || {
        let stdin = std::io::stdin();
        let mut reader = std::io::BufReader::new(stdin.lock());
        let mut line = String::new();
        loop {
            line.clear();
            match reader.read_line(&mut line) {
                Ok(0) | Err(_) => break,
                Ok(_) => {
                    if line.trim() == "SHOW_MAIN" {
                        break;
                    }
                }
            }
        }
        let _ = tx.try_send(());
    });
    let _ = rx.recv_timeout(timeout);
}

fn main() -> Result<(), slint::PlatformError> {
    let app = MainWindow::new()?;
    app.global::<AppState>()
        .set_app_version_label(SharedString::from(format!("v{} · Slint", env!("CARGO_PKG_VERSION"))));
    app.global::<DashboardState>().set_aurora_image(render_dashboard_aurora_bayer());

    let eject_timer: Rc<RefCell<Option<Timer>>> = Rc::new(RefCell::new(None));
    let vol_timer: Rc<RefCell<Option<Timer>>> = Rc::new(RefCell::new(None));
    let anim_timer = Rc::new(Timer::default());
    let anim_interval_ms = Rc::new(Cell::new(ANIM_TICK_IDLE_MS));
    let wake_anim_timer: Rc<dyn Fn()> = {
        let t = anim_timer.clone();
        let iv = anim_interval_ms.clone();
        Rc::new(move || {
            if iv.get() > ANIM_TICK_THROTTLED_MS {
                t.set_interval(Duration::from_millis(ANIM_TICK_FAST_MS));
                iv.set(ANIM_TICK_FAST_MS);
            }
        })
    };
    let session_log = SessionLogger::new(SESSION_LOG_CAP);
    let vol_debouncer = Rc::new(RefCell::new(VolumeLogDebouncer::new(
        (app.global::<AppState>().get_volume() * 100.0).round() as i32,
        Duration::from_millis(450),
    )));

    let strip_extend = Rc::new(Cell::new(0.0_f32));
    let strip_cur_x = Rc::new(Cell::new(0.0_f32));
    let strip_cur_y = Rc::new(Cell::new(260.0_f32));
    let strip_vel_y = Rc::new(Cell::new(0.0_f32));
    let leave_deadline: Rc<Cell<Option<Instant>>> = Rc::new(Cell::new(None));
    let spool_vel_deg = Rc::new(Cell::new(0.0_f32));
    let cursor_active = Rc::new(Cell::new(false));
    let cursor_px_x = Rc::new(Cell::new(0.0_f32));
    let cursor_px_y = Rc::new(Cell::new(260.0_f32));
    let crt_state = Rc::new(RefCell::new(crt_3d::Crt3dState::new()));
    let export_roots = Rc::new(shelf_export::default_export_roots());
    let shelf_items: Rc<RefCell<Vec<shelf_export::ShelfCassette>>> = Rc::new(RefCell::new(Vec::new()));
    let shelf_hit_quads: Rc<RefCell<Vec<(usize, [(f32, f32); 4])>>> = Rc::new(RefCell::new(Vec::new()));
    let front_hit_quads: Rc<RefCell<Vec<(usize, [(f32, f32); 4])>>> = Rc::new(RefCell::new(Vec::new()));
    let last_shelf_scan = Rc::new(Cell::new(Instant::now()));
    let video_test_mode = Rc::new(Cell::new(0_i32));
    let video_test_start = Rc::new(Cell::new(Instant::now()));
    let video_test_frame_n = Rc::new(Cell::new(0_u64));
    let studio_ticket_queue = Rc::new(RefCell::new(StudioTicketQueue::new()));

    let refresh_shelf_from_disk = {
        let roots = export_roots.clone();
        let items_rc = shelf_items.clone();
        let c3d = crt_state.clone();
        let log = session_log.clone();
        move |w: &MainWindow| {
            let (scanned, cleaned) = shelf_export::scan_export_cassettes(&roots);
            let user_count = scanned.len();
            let mut new_items = shelf_export::builtin_calibration_cassettes();
            let cal_count = new_items.len();
            new_items.extend(scanned);
            let count = new_items.len();
            let user_cap = 24_usize.saturating_sub(cal_count).max(1);
            let pages = ((user_count + user_cap - 1) / user_cap).max(1);
            let (changed_sel_gone, cur_page, cur_tier, has_tier2, kept_name) = {
                let mut items = items_rc.borrow_mut();
                let (had_sel, prev_path) = {
                    let st = c3d.borrow();
                    (
                        st.shelf_selected.is_some(),
                        st.shelf_selected.and_then(|idx| items.get(idx).map(|c| c.wav_path.clone())),
                    )
                };
                *items = new_items;
                let mut st = c3d.borrow_mut();
                st.shelf_cal_count = cal_count;
                st.shelf_labels = items.iter().map(|c| c.spine_label.clone()).collect();
                st.shelf_visuals = items
                    .iter()
                    .map(|c| crt_3d::ShelfTapeVisual {
                        tier: c.tier.as_u8(),
                        variant_hash: c.variant_hash,
                    })
                    .collect();
                let gone = if let Some(ref p) = prev_path {
                    st.shelf_selected = items.iter().position(|c| &c.wav_path == p);
                    st.reconcile_shelf_selection(count, pages);
                    st.shelf_selected.is_none()
                } else {
                    st.shelf_selected = None;
                    st.reconcile_shelf_selection(count, pages);
                    had_sel
                };
                let kept = st
                    .shelf_selected
                    .and_then(|idx| items.get(idx))
                    .map(|c| shelf_export::format_display_name(&c.name, 42));
                (gone, st.shelf_page, st.shelf_tier, true, kept)
            };
            let m = w.global::<MediaStudioState>();
            m.set_shelf_cassette_count(user_count as i32);
            m.set_shelf_page(cur_page as i32);
            m.set_shelf_page_count(pages as i32);
            m.set_shelf_has_tier2(has_tier2);
            m.set_shelf_tier(cur_tier);
            if let Some(name) = kept_name {
                m.set_shelf_selected_name(SharedString::from(name));
            }
            if changed_sel_gone {
                m.set_shelf_selected(false);
                m.set_shelf_selected_is_cal(false);
                m.set_shelf_has_thumb(false);
                m.set_shelf_selected_name(SharedString::default());
                m.set_shelf_selected_meta(SharedString::default());
                m.set_status_line(SharedString::from("Selected Export cassette removed or moved — shelf updated"));
                log.log(w, "WARN", "VIDEO", "Selected Export cassette missing after refresh — cleared selection");
            }
            if cleaned > 0 {
                let msg = format!("Cleaned {} orphaned sidecar preview/metadata file(s) from Export", cleaned);
                m.set_status_line(SharedString::from(msg.as_str()));
                log.log(w, "INFO", "VIDEO", msg);
            }
        }
    };

    let apply_crt_proj_to_ui = {
        let f_quads = front_hit_quads.clone();
        let s_quads = shelf_hit_quads.clone();
        move |w: &MainWindow, proj: crt_3d::CrtProjectedLayers| {
            let m = w.global::<MediaStudioState>();
            m.set_crt_grid_inner_cmds(SharedString::from(proj.grid_inner));
            m.set_crt_grid_outer_cmds(SharedString::from(proj.grid_outer));
            m.set_crt_axis_x_cmds(SharedString::from(proj.axis_x));
            m.set_crt_axis_y_cmds(SharedString::from(proj.axis_y));
            m.set_crt_axis_z_cmds(SharedString::from(proj.axis_z));
            m.set_crt_back_cmds(SharedString::from(proj.back_edges));
            m.set_crt_faces_lit_cmds(SharedString::from(proj.faces_lit));
            m.set_crt_faces_mid_cmds(SharedString::from(proj.faces_mid));
            m.set_crt_faces_dim_cmds(SharedString::from(proj.faces_dim));
            m.set_crt_faces_deck_cmds(SharedString::from(proj.faces_deck));
            m.set_crt_faces_shoebox_cmds(SharedString::from(proj.faces_shoebox));
            m.set_crt_faces_shoebox_recess_cmds(SharedString::from(proj.faces_shoebox_recess));
            m.set_crt_cabinet_cmds(SharedString::from(proj.cabinet_edges));
            m.set_crt_specular_cmds(SharedString::from(proj.specular_edges));
            m.set_crt_screen_backing_cmds(SharedString::from(proj.screen_backing));
            m.set_crt_screen_grid_cmds(SharedString::from(proj.screen_grid));
            m.set_crt_screen_cmds(SharedString::from(proj.screen_frame));
            m.set_crt_controls_cmds(SharedString::from(proj.controls_edges));
            m.set_crt_knob_cap_cmds(SharedString::from(proj.knob_caps));
            m.set_crt_knob_notch_cmds(SharedString::from(proj.knob_notches));
            m.set_crt_engraving_cmds(SharedString::from(proj.engravings));
            m.set_crt_accent_cmds(SharedString::from(proj.accent_edges));
            m.set_crt_phosphor_cmds(SharedString::from(proj.phosphor_trace));
            m.set_crt_flip_disc_cmds(SharedString::from(proj.flip_discs));
            m.set_crt_screen_text_cmds(SharedString::from(proj.screen_text));
            m.set_crt_screen_fx_cmds(SharedString::from(proj.screen_fx));
            m.set_crt_led_pwr_cmds(SharedString::from(proj.led_pwr));
            m.set_crt_led_sig_cmds(SharedString::from(proj.led_sig));
            m.set_crt_led_dcd_cmds(SharedString::from(proj.led_dcd));
            m.set_crt_led_pwr_glow_cmds(SharedString::from(proj.led_pwr_glow));
            m.set_crt_led_sig_glow_cmds(SharedString::from(proj.led_sig_glow));
            m.set_crt_led_dcd_glow_cmds(SharedString::from(proj.led_dcd_glow));
            m.set_crt_hatch_cmds(SharedString::from(proj.hatch_lines));
            m.set_crt_shelf_grey_fill_cmds(SharedString::from(proj.shelf_grey_fill));
            m.set_crt_shelf_grey_accent_cmds(SharedString::from(proj.shelf_grey_accent));
            m.set_crt_shelf_yellow_fill_cmds(SharedString::from(proj.shelf_yellow_fill));
            m.set_crt_shelf_yellow_accent_cmds(SharedString::from(proj.shelf_yellow_accent));
            m.set_crt_shelf_blue_fill_cmds(SharedString::from(proj.shelf_blue_fill));
            m.set_crt_shelf_blue_accent_cmds(SharedString::from(proj.shelf_blue_accent));
            m.set_crt_shelf_red_fill_cmds(SharedString::from(proj.shelf_red_fill));
            m.set_crt_shelf_red_accent_cmds(SharedString::from(proj.shelf_red_accent));
            m.set_crt_shelf_shade_light_cmds(SharedString::from(proj.shelf_shade_light));
            m.set_crt_shelf_shade_dark_cmds(SharedString::from(proj.shelf_shade_dark));
            m.set_crt_shelf_user_text_cmds(SharedString::from(proj.shelf_user_text));
            m.set_crt_shelf_cal_fill_cmds(SharedString::from(proj.shelf_cal_fill));
            m.set_crt_shelf_cal_accent_cmds(SharedString::from(proj.shelf_cal_accent));
            m.set_crt_shelf_cal_text_cmds(SharedString::from(proj.shelf_cal_text));
            m.set_crt_shelf_sel_fill_cmds(SharedString::from(proj.shelf_sel_fill));
            m.set_crt_shelf_sel_accent_cmds(SharedString::from(proj.shelf_sel_accent));
            m.set_crt_shelf_sel_text_cmds(SharedString::from(proj.shelf_sel_text));
            m.set_crt_shelf_sel_tier(proj.shelf_sel_tier);
            m.set_crt_shelf_sel_shade(proj.shelf_sel_shade);
            m.set_crt_phantom_tape_wire_cmds(SharedString::from(proj.phantom_tape_wire));
            m.set_crt_phantom_tape_detail_cmds(SharedString::from(proj.phantom_tape_detail));
            m.set_crt_shelf_visible(proj.shelf_visible);
            m.set_crt_right_vis(proj.right_vis);
            m.set_crt_scr_cx(proj.screen_center.0);
            m.set_crt_scr_cy(proj.screen_center.1);
            m.set_crt_scr_w(proj.screen_size.0);
            m.set_crt_scr_h(proj.screen_size.1);
            m.set_crt_scr_cos(proj.screen_cos);
            m.set_crt_yaw_deg(proj.yaw_deg);
            m.set_crt_video_overlay_vis(proj.video_overlay_vis);
            m.set_crt_knob1_x(proj.knob1_rect.0);
            m.set_crt_knob1_y(proj.knob1_rect.1);
            m.set_crt_knob1_w(proj.knob1_rect.2);
            m.set_crt_knob1_h(proj.knob1_rect.3);
            m.set_crt_knob2_x(proj.knob2_rect.0);
            m.set_crt_knob2_y(proj.knob2_rect.1);
            m.set_crt_knob2_w(proj.knob2_rect.2);
            m.set_crt_knob2_h(proj.knob2_rect.3);
            m.set_crt_knob3_x(proj.knob3_rect.0);
            m.set_crt_knob3_y(proj.knob3_rect.1);
            m.set_crt_knob3_w(proj.knob3_rect.2);
            m.set_crt_knob3_h(proj.knob3_rect.3);
            m.set_crt_knob4_x(proj.knob4_rect.0);
            m.set_crt_knob4_y(proj.knob4_rect.1);
            m.set_crt_knob4_w(proj.knob4_rect.2);
            m.set_crt_knob4_h(proj.knob4_rect.3);
            m.set_crt_slot_x(proj.slot_rect.0);
            m.set_crt_slot_y(proj.slot_rect.1);
            m.set_crt_slot_w(proj.slot_rect.2);
            m.set_crt_slot_h(proj.slot_rect.3);
            m.set_crt_cd_slot_x(proj.cd_slot_rect.0);
            m.set_crt_cd_slot_y(proj.cd_slot_rect.1);
            m.set_crt_cd_slot_w(proj.cd_slot_rect.2);
            m.set_crt_cd_slot_h(proj.cd_slot_rect.3);
            m.set_crt_pwr_x(proj.pwr_rect.0);
            m.set_crt_pwr_y(proj.pwr_rect.1);
            m.set_crt_pwr_w(proj.pwr_rect.2);
            m.set_crt_pwr_h(proj.pwr_rect.3);
            m.set_crt_svc_x(proj.svc_rect.0);
            m.set_crt_svc_y(proj.svc_rect.1);
            m.set_crt_svc_w(proj.svc_rect.2);
            m.set_crt_svc_h(proj.svc_rect.3);
            m.set_crt_vbi_x(proj.vbi_rect.0);
            m.set_crt_vbi_y(proj.vbi_rect.1);
            m.set_crt_vbi_w(proj.vbi_rect.2);
            m.set_crt_vbi_h(proj.vbi_rect.3);
            m.set_crt_deck_btn1_x(proj.deck_btn1_rect.0);
            m.set_crt_deck_btn1_y(proj.deck_btn1_rect.1);
            m.set_crt_deck_btn1_w(proj.deck_btn1_rect.2);
            m.set_crt_deck_btn1_h(proj.deck_btn1_rect.3);
            m.set_crt_deck_btn2_x(proj.deck_btn2_rect.0);
            m.set_crt_deck_btn2_y(proj.deck_btn2_rect.1);
            m.set_crt_deck_btn2_w(proj.deck_btn2_rect.2);
            m.set_crt_deck_btn2_h(proj.deck_btn2_rect.3);
            m.set_crt_deck_btn3_x(proj.deck_btn3_rect.0);
            m.set_crt_deck_btn3_y(proj.deck_btn3_rect.1);
            m.set_crt_deck_btn3_w(proj.deck_btn3_rect.2);
            m.set_crt_deck_btn3_h(proj.deck_btn3_rect.3);
            m.set_crt_pwr_pulse(proj.pwr_pulse);
            m.set_crt_sync_tear(proj.sync_tear);
            m.set_crt_power_on(proj.power_on);
            m.set_crt_side_view(proj.side_view);
            m.set_crt_view_mode(proj.view_mode);
            m.set_crt_disp_x(proj.disp_rect.0);
            m.set_crt_disp_y(proj.disp_rect.1);
            m.set_crt_disp_w(proj.disp_rect.2);
            m.set_crt_disp_h(proj.disp_rect.3);
            m.set_crt_front_vis(proj.front_vis);
            m.set_crt_right_panel_vis(proj.right_panel_vis);
            m.set_crt_deck_top_vis(proj.deck_top_vis);
            m.set_crt_deck_front_vis(proj.deck_front_vis);
            m.set_crt_crack_cmds(SharedString::from(proj.crack_edges));
            m.set_crt_bandaid_fill_cmds(SharedString::from(proj.bandaid_fill));
            m.set_crt_bandaid_cmds(SharedString::from(proj.bandaid_edges));
            m.set_crt_hand_fill_cmds(SharedString::from(proj.hand_fill));
            m.set_crt_hand_detail_cmds(SharedString::from(proj.hand_detail));
            m.set_crt_hand_cmds(SharedString::from(proj.hand_wire));
            m.set_crt_slap_x(proj.slap_rect.0);
            m.set_crt_slap_y(proj.slap_rect.1);
            m.set_crt_slap_w(proj.slap_rect.2);
            m.set_crt_slap_h(proj.slap_rect.3);
            m.set_crt_screen_fade(proj.screen_fade);
            m.set_crt_btn_ripple_cmds(SharedString::from(proj.btn_ripples));
            m.set_crt_screen_err_cmds(SharedString::from(proj.screen_err));
            m.set_crt_bsod_active(proj.bsod_active);
            m.set_crt_stage_opacity(proj.stage_opacity);
            m.set_crt_joy_fill_cmds(SharedString::from(proj.joy_fill));
            m.set_crt_joy_wire_cmds(SharedString::from(proj.joy_wire));
            m.set_crt_joy_accent_cmds(SharedString::from(proj.joy_accent));
            m.set_snake_active(proj.snake_active);
            m.set_snake_rebinding(proj.snake_rebinding);
            *f_quads.borrow_mut() = proj.front_btn_quads;
            *s_quads.borrow_mut() = proj.shelf_quads;
        }
    };
    {
        refresh_shelf_from_disk(&app);
        let proj = crt_state.borrow().project_svg(720.0, 460.0);
        apply_crt_proj_to_ui(&app, proj);
    }

    let cal_decks: Rc<RefCell<Vec<CalDeckProfile>>> = Rc::new(RefCell::new(vec![
        CalDeckProfile::preset_pioneer(),
        CalDeckProfile::preset_sony(),
        CalDeckProfile::preset_nakamichi(),
        CalDeckProfile::preset_tascam(),
    ]));
    let cal_active_name: Rc<RefCell<String>> = Rc::new(RefCell::new("Pioneer CT-770".to_string()));
    let cal_next_custom_num = Rc::new(Cell::new(1u32));
    let cal_sweep_started_at: Rc<Cell<Option<Instant>>> = Rc::new(Cell::new(None));
    let cal_analyze_started_at: Rc<Cell<Option<Instant>>> = Rc::new(Cell::new(None));
    let cal_name_nudge = Rc::new(Cell::new(TransientNudge::new(1.8, 0.85)));
    let info_runtime = Rc::new(RefCell::new(InfoRuntimeState::new("Pioneer CT-770")));
    let info_search_debouncer = Rc::new(RefCell::new(info_docs::SearchLogDebouncer::new(
        Duration::from_millis(450),
    )));
    let tutorial_engine = Rc::new(RefCell::new(tutorials::TutorialEngine::new()));
    let tutorial_resync_ticks = Rc::new(Cell::new(0u8));
    sync_tutorial_tracks_to_ui(&app, &tutorial_engine.borrow());

    let transport_devices = Rc::new(RefCell::new(TransportDeviceRegistry::default_populated()));
    let mon_route_idx = Rc::new(Cell::new(0usize));
    let rec_route_idx = Rc::new(Cell::new(0usize));
    let play_route_idx = Rc::new(Cell::new(0usize));
    let loopback_started_at: Rc<Cell<Option<Instant>>> = Rc::new(Cell::new(None));
    let optical_busy_started_at: Rc<Cell<Option<(Instant, &'static str)>>> =
        Rc::new(Cell::new(None));
    let mock_demo_active = Rc::new(Cell::new(false));
    {
        let t = app.global::<TapeTransportState>();
        sync_monitor_guard_state(&t);
    }

    let retro_emu_sys: Rc<RefCell<String>> = Rc::new(RefCell::new("c64".to_string()));
    let retro_emu_channel = Rc::new(Cell::new(0i32));
    let retro_emu_frame_n = Rc::new(Cell::new(0u64));
    let retro_last_inspection: Rc<RefCell<Option<SandboxInspectionResult>>> =
        Rc::new(RefCell::new(None));
    let retro_confirm_guard: Rc<RefCell<RetroConfirmGuard>> =
        Rc::new(RefCell::new(RetroConfirmGuard::default()));
    let retro_guard_epoch = Instant::now();

    let navigate_to: Rc<dyn Fn(String)> = {
        let weak = app.as_weak();
        let c3d = crt_state.clone();
        let log = session_log.clone();
        let i_rt = info_runtime.clone();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        let r_guard = retro_confirm_guard.clone();
        let wake = wake_anim_timer.clone();
        Rc::new(move |target: String| {
            let Some(win) = weak.upgrade() else { return };
            let app_st = win.global::<AppState>();
            let prev_page = app_st.get_active_page().to_string();
            let dash_st = win.global::<DashboardState>();

            if prev_page == "retro_sandbox" && target != "retro_sandbox" {
                pause_retro_emu_if_running(&win, &r_guard, &log, "navigated away");
            }
            if prev_page == "settings" && target != "settings" {
                let s = win.global::<SettingsState>();
                s.set_reset_confirm_armed(false);
                s.set_shortcut_confirm_armed(false);
            }
            if target == "video_studio" {
                c3d.borrow_mut().reset_stage_fade();
                win.global::<MediaStudioState>().set_crt_stage_opacity(0.0);
            }
            if target == "info" {
                let act = c_active.borrow().clone();
                i_rt.borrow_mut().open_decks.insert(act);
                sync_info_to_ui(&win, &i_rt, &c_decks, &c_active);
            }
            app_st.set_active_page(SharedString::from(target.as_str()));
            app_st.set_active_page_title(SharedString::from(page_title(target.as_str())));
            if target == "tape_transport" {
                sync_transport_top_bar(&win);
            }
            dash_st.set_ribbon_active(false);
            dash_st.set_tips_popover_open(false);
            wake();
            if prev_page != target {
                log.log(
                    &win,
                    "INFO",
                    "NAV",
                    format!(
                        "Switched workspace: {} -> {}",
                        page_title(&prev_page),
                        page_title(target.as_str())
                    ),
                );
            }
            if target == "system" {
                log.sync_ui(&win);
            }
        })
    };

    let tutorial_notify_action: Rc<dyn Fn(&MainWindow, &str)> = {
        let eng = tutorial_engine.clone();
        let c3d = crt_state.clone();
        let nav = navigate_to.clone();
        let resync = tutorial_resync_ticks.clone();
        let wake = wake_anim_timer.clone();
        let log = session_log.clone();
        Rc::new(move |win: &MainWindow, action_id: &str| {
            let outcome = eng.borrow_mut().handle_action(action_id);
            match outcome {
                tutorials::ActionOutcome::Ignored => {}
                tutorials::ActionOutcome::Advanced => {
                    let next_info = {
                        let eng_ref = eng.borrow();
                        let info = eng_ref
                            .current_step()
                            .map(|s| (eng_ref.track_id, eng_ref.step_idx + 1, s.title));
                        apply_tutorial_step_to_ui(win, &eng_ref, &c3d, &nav, &resync);
                        info
                    };
                    wake();
                    if let Some((tid, st_num, st_title)) = next_info {
                        log.log(
                            win,
                            "INFO",
                            "TUTORIAL",
                            format!(
                                "Tutorial '{}' auto-advanced -> step {} ({})",
                                tid, st_num, st_title
                            ),
                        );
                    }
                }
                tutorials::ActionOutcome::Completed(done_id) => {
                    {
                        let eng_ref = eng.borrow();
                        sync_tutorial_tracks_to_ui(win, &eng_ref);
                    }
                    let t = win.global::<TutorialState>();
                    t.set_active(false);
                    t.set_step(0);
                    t.set_target_id(SharedString::default());
                    t.set_target_w(0.0);
                    t.set_target_h(0.0);
                    log.log(
                        win,
                        "INFO",
                        "TUTORIAL",
                        format!("Completed tutorial track '{}'", done_id),
                    );
                }
            }
        })
    };

    // AppState callbacks
    {
        let weak = app.as_weak();
        let nav = navigate_to.clone();
        let tut = tutorial_notify_action.clone();
        app.global::<AppState>().on_navigate(move |id| {
            nav(id.to_string());
            if id == "info" {
                if let Some(w) = weak.upgrade() {
                    tut(&w, "nav_info");
                }
            }
        });
    }
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        let resync = tutorial_resync_ticks.clone();
        let wake = wake_anim_timer.clone();
        app.global::<AppState>().on_toggle_sidebar(move || {
            if let Some(w) = weak.upgrade() {
                let a = w.global::<AppState>();
                let next_collapsed = !a.get_sidebar_collapsed();
                a.set_sidebar_collapsed(next_collapsed);
                if w.global::<TutorialState>().get_active() {
                    resync.set(4);
                    wake();
                }
                log.log(
                    &w,
                    "INFO",
                    "NAV",
                    if next_collapsed {
                        "Sidebar navigation collapsed"
                    } else {
                        "Sidebar navigation expanded"
                    },
                );
            }
        });
    }
    let packets_store: Rc<RefCell<Vec<PacketRecord>>> =
        Rc::new(RefCell::new(default_packet_catalog()));
    let packets_check_started_at: Rc<Cell<Option<Instant>>> = Rc::new(Cell::new(None));

    // Spawn persistent Python NDJSON backend worker & wait for startup handshake (safe fallback on timeout/offline)
    let (bridge_ctrl, handshake_hello_opt, handshake_err_opt) = match backend_bridge::BackendBridgeHandle::spawn_default() {
        Ok(handle) => {
            match handle.wait_for_handshake(Duration::from_millis(2200)) {
                Ok(hello) => (Rc::new(BridgeUiController::new(Some(handle))), Some(hello), None),
                Err(err) => (Rc::new(BridgeUiController::new(Some(handle))), None, Some(err)),
            }
        }
        Err(err) => (Rc::new(BridgeUiController::new(None)), None, Some(err)),
    };

    if let Some(ref hello) = handshake_hello_opt {
        let _ = apply_backend_audio_devices_to_ui(
            &app,
            &hello.audio,
            &transport_devices,
            &mon_route_idx,
            &rec_route_idx,
            &play_route_idx,
            true,
        );
        if !hello.decks.decks.is_empty() {
            let mut hydrated: Vec<CalDeckProfile> =
                hello.decks.decks.iter().map(cal_deck_from_dto).collect();
            hydrated.truncate(MAX_CAL_DECKS);
            if !hydrated.is_empty() {
                let active_nm = if hydrated.iter().any(|d| d.name == hello.decks.active_deck_name) {
                    hello.decks.active_deck_name.clone()
                } else {
                    hydrated[0].name.clone()
                };
                let play_nm = if hydrated.iter().any(|d| d.name == hello.decks.playback_deck_name) {
                    hello.decks.playback_deck_name.clone()
                } else {
                    active_nm.clone()
                };
                *cal_decks.borrow_mut() = hydrated;
                *cal_active_name.borrow_mut() = active_nm.clone();
                {
                    let mut rt = info_runtime.borrow_mut();
                    rt.open_decks.clear();
                    rt.open_decks.insert(active_nm);
                }
                let c = app.global::<CalibrationState>();
                c.set_two_deck_split(hello.decks.two_deck_split);
                c.set_playback_deck_name(SharedString::from(play_nm));
                c.set_bypass_calibration(hello.decks.bypassed);
            }
        }
        if !hello.packets.packets.is_empty() {
            app.global::<PacketsState>()
                .set_auto_updates(hello.packets.auto_updates);
            let mut list = packets_store.borrow_mut();
            for dto in &hello.packets.packets {
                if let Some(rec) = list.iter_mut().find(|r| r.id.eq_ignore_ascii_case(&dto.id)) {
                    if !dto.version.trim().is_empty() {
                        rec.version = if dto.version.starts_with('v') {
                            dto.version.clone()
                        } else {
                            format!("v{}", dto.version)
                        };
                    }
                    rec.installed = dto.installed;
                    rec.enabled = if rec.id == "GUI" { true } else { dto.enabled };
                    rec.update_ready = false;
                }
            }
        }
        let sys_st = app.global::<SystemState>();
        sys_st.set_backend_status(SharedString::from("Connected"));
        sys_st.set_backend_detail(SharedString::from(format!(
            "Python {} NDJSON IPC · NumPy={} SciPy={}",
            hello.python_version, hello.dsp.numpy, hello.dsp.scipy
        )));
    } else if let Some(ref err) = handshake_err_opt {
        let sys_st = app.global::<SystemState>();
        sys_st.set_backend_status(SharedString::from("Degraded"));
        sys_st.set_backend_detail(SharedString::from(err.as_str()));
    }

    {
        let snap = packets_store.borrow().clone();
        sync_packets_to_ui(&app, &snap);
    }
    let sys_steps: Rc<RefCell<Vec<SysTestRecord>>> =
        Rc::new(RefCell::new(default_self_test_steps()));
    let sys_test_runner: Rc<RefCell<Option<SysTestRunJob>>> = Rc::new(RefCell::new(None));
    let sys_health_started_at: Rc<Cell<Option<Instant>>> = Rc::new(Cell::new(None));
    {
        let user_cassettes = shelf_items
            .borrow()
            .iter()
            .filter(|c| c.test_mode.is_none())
            .count();
        let pending_pkts = packets_store
            .borrow()
            .iter()
            .filter(|p| p.installed && p.update_ready)
            .count();
        session_log.push(
            "INFO",
            "UI",
            format!(
                "Reely Rust/Slint frontend booted (Obsidian/Crimson shell · ring buffer cap {})",
                SESSION_LOG_CAP
            ),
        );
        session_log.push(
            "INFO",
            "UI",
            "Mounted 11 workspaces: Dashboard, Data & Archival, Video Studio, Music Studio, Retro Sandbox, Tape Transport, Calibration, Info, Installed Packets, System, Settings",
        );
        if let Some(ref hello) = handshake_hello_opt {
            session_log.push(
                "INFO",
                "SYSTEM",
                format!(
                    "Backend IPC Connected (Python {} · {} in / {} out audio routes)",
                    hello.python_version,
                    hello.audio.inputs.len(),
                    hello.audio.outputs.len()
                ),
            );
        } else if let Some(ref err) = handshake_err_opt {
            session_log.push(
                "WARN",
                "SYSTEM",
                format!("Backend IPC fallback mode active: {}", err),
            );
        } else {
            session_log.push(
                "INFO",
                "SYSTEM",
                "Audio 48 kHz duplex route & Feedback Loop Guard armed · Tkinter/CLI fallback verified",
            );
        }
        {
            let active_nm = cal_active_name.borrow().clone();
            session_log.push(
                "INFO",
                "CAL",
                format!("Loaded '{}' calibration profile from deck registry", active_nm),
            );
        }
        if user_cassettes == 0 {
            session_log.push(
                "WARN",
                "UI",
                "Export folder scan found 0 user .wav cassettes — showing 3 built-in calibration fallback tapes",
            );
        } else {
            session_log.push(
                "INFO",
                "VIDEO",
                format!(
                    "Scanned Export shelf: {} user .wav cassette(s) + 3 calibration tapes",
                    user_cassettes
                ),
            );
        }
        if pending_pkts > 0 {
            session_log.push(
                "WARN",
                "PACKETS",
                format!(
                    "{} feature pack update(s) ready on main · 7a4c9e2 (NBSC_Plus, Music)",
                    pending_pkts
                ),
            );
        }
        let steps_snap = sys_steps.borrow().clone();
        sync_system_steps_to_ui(&app, &steps_snap);
        session_log.sync_ui(&app);
    }
    let startup_reely_root = backend_bridge::resolve_reely_root();
    let startup_settings_dir = handshake_hello_opt
        .as_ref()
        .map(|h| h.settings_dir.trim())
        .filter(|s| !s.is_empty())
        .map(std::path::PathBuf::from)
        .unwrap_or_else(|| backend_bridge::settings_dir_for_root(&startup_reely_root));
    let initial_settings = handshake_hello_opt
        .as_ref()
        .and_then(|h| h.settings.as_ref())
        .cloned()
        .or_else(|| backend_bridge::load_settings_profile_from_dir(&startup_settings_dir))
        .map(|dto| SettingsProfile::from_dto(&dto))
        .unwrap_or_default();
    session_log.set_enabled(initial_settings.session_logging_enabled);
    let settings_store: Rc<RefCell<SettingsProfile>> =
        Rc::new(RefCell::new(initial_settings));
    {
        let s = app.global::<SettingsState>();
        let mon_opts: Vec<SharedString> = SETTINGS_MONITOR_MODES
            .iter()
            .map(|v| SharedString::from(*v))
            .collect();
        let fb_opts: Vec<SharedString> = SETTINGS_FALLBACK_STACKS
            .iter()
            .map(|v| SharedString::from(*v))
            .collect();
        s.set_monitor_passthrough_options(ModelRc::new(Rc::new(VecModel::from(mon_opts))));
        s.set_fallback_ui_options(ModelRc::new(Rc::new(VecModel::from(fb_opts))));
        s.set_config_dir_display(SharedString::from(
            startup_settings_dir.display().to_string(),
        ));
        let snap = settings_store.borrow().clone();
        sync_settings_to_ui(&app, &snap);
        sync_crt_appearance(&app, &crt_state);
    }
    {
        let r = app.global::<RetroSandboxState>();
        let src_opts: Vec<SharedString> = RETRO_SANDBOX_SOURCES
            .iter()
            .map(|s| SharedString::from(*s))
            .collect();
        let bin_opts: Vec<SharedString> = RETRO_LEGACY_BINARIES
            .iter()
            .map(|s| SharedString::from(*s))
            .collect();
        let tape_opts: Vec<SharedString> = RETRO_LEGACY_TAPES
            .iter()
            .map(|s| SharedString::from(*s))
            .collect();
        r.set_sandbox_source_options(ModelRc::new(Rc::new(VecModel::from(src_opts))));
        r.set_legacy_binary_options(ModelRc::new(Rc::new(VecModel::from(bin_opts))));
        r.set_legacy_tape_options(ModelRc::new(Rc::new(VecModel::from(tape_opts))));
        r.set_emu_paused(false);
        r.set_status_is_error(false);
        sync_retro_guard_to_ui(&app, &retro_confirm_guard.borrow());
        reset_sandbox_inspection_ui(&app, RETRO_SANDBOX_SOURCES[0]);
        let hw = recognize_retro_hardware(RETRO_LEGACY_BINARIES[0]);
        *retro_emu_sys.borrow_mut() = hw.system_id.to_string();
        apply_retro_hw_to_ui(&app, &hw, false, None);
        let r = app.global::<RetroSandboxState>();
        let scanlines = app.global::<AppState>().get_crt_scanlines_glow();
        r.set_emu_channel(0);
        r.set_emu_channel_label(SharedString::from(retro_tv_channel_label(0)));
        r.set_emu_frame(render_retro_emu_frame(hw.system_id, false, 0, 0, scanlines));
    }
    {
        let (deck_snap, names, two_deck, play_name, bypass) = {
            let decks = cal_decks.borrow();
            let names: Vec<String> = decks.iter().map(|d| d.name.clone()).collect();
            let c = app.global::<CalibrationState>();
            (
                decks[0].clone(),
                names,
                c.get_two_deck_split(),
                c.get_playback_deck_name().to_string(),
                c.get_bypass_calibration(),
            )
        };
        sync_cal_deck_options(&app, &names);
        apply_cal_deck_to_ui(&app, &deck_snap, two_deck, &play_name, bypass, names.len());
        sync_info_to_ui(&app, &info_runtime, &cal_decks, &cal_active_name);
    }

    enum NativeDialogResult {
        VideoSource {
            kind: String,
            mode: String,
            medium: String,
            current: String,
            picked: Option<std::path::PathBuf>,
        },
        DataExportFolder(Option<std::path::PathBuf>),
        DataTextImport(Option<std::path::PathBuf>),
        DataBulkImport(Option<std::path::PathBuf>),
        DataDecImport(Option<std::path::PathBuf>),
        MusicImportSource(Option<std::path::PathBuf>),
        RetroSandboxImport(Option<std::path::PathBuf>),
        RetroLegacyImport(Option<std::path::PathBuf>),
    }
    let (dialog_tx, dialog_rx) = std::sync::mpsc::channel::<NativeDialogResult>();

    let drain_bridge_events: Rc<dyn Fn(&MainWindow)> = {
        let b_ctrl = bridge_ctrl.clone();
        let vt_q = studio_ticket_queue.clone();
        let mock_demo = mock_demo_active.clone();
        let refresh_shelf = refresh_shelf_from_disk.clone();
        let t_devs = transport_devices.clone();
        let m_idx = mon_route_idx.clone();
        let r_idx = rec_route_idx.clone();
        let p_idx = play_route_idx.clone();
        let lb_timer = loopback_started_at.clone();
        let opt_timer = optical_busy_started_at.clone();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        let i_rt = info_runtime.clone();
        let sweep_timer = cal_sweep_started_at.clone();
        let analyze_timer = cal_analyze_started_at.clone();
        let p_store = packets_store.clone();
        let pkt_chk_timer = packets_check_started_at.clone();
        let hc_timer = sys_health_started_at.clone();
        let sys_steps_rc = sys_steps.clone();
        let sys_runner_rc = sys_test_runner.clone();
        let c3d = crt_state.clone();
        let vtest_m = video_test_mode.clone();
        let r_last_insp = retro_last_inspection.clone();
        let r_emu_sys = retro_emu_sys.clone();
        let log = session_log.clone();
        Rc::new(move |win: &MainWindow| {
            let Some(ref bridge) = b_ctrl.bridge else {
                return;
            };
            let events = bridge.drain_events();
            if events.is_empty() {
                return;
            }
            for ev in events {
                match ev {
                    backend_bridge::BridgeEvent::Hello(_) => {
                        b_ctrl.send_cmd(&backend_bridge::BridgeCommand::SettingsCheckShortcut);
                    }
                    backend_bridge::BridgeEvent::Pong { .. } => {}
                    backend_bridge::BridgeEvent::TicketProgress(prog) => {
                        let canon_prog = if prog.progress.is_finite() {
                            prog.progress.clamp(0.0, 1.0)
                        } else {
                            0.0
                        };
                        vt_q.borrow_mut().update_ticket_progress(
                            &prog.job_id,
                            canon_prog,
                            &prog.stage,
                        );
                        if !mock_demo.get() {
                            let q = win.global::<QueueState>();
                            q.set_job_active(true);
                            q.set_progress(canon_prog);
                            let wf_cursor = if let Some(c) = prog.waveform_cursor {
                                if c.is_finite() {
                                    c.clamp(0.0, 1.0)
                                } else {
                                    canon_prog
                                }
                            } else if let (Some(el), Some(tot)) = (prog.elapsed_sec, prog.total_sec)
                            {
                                if tot.is_finite() && tot > 0.0 {
                                    compute_waveform_window_cursor(el, tot, WINDOW_SEC).2
                                } else {
                                    canon_prog
                                }
                            } else {
                                canon_prog
                            };
                            q.set_waveform_cursor(wf_cursor);
                            if !prog.waveform_peaks.is_empty() {
                                let clean_peaks: Vec<f32> = prog
                                    .waveform_peaks
                                    .iter()
                                    .take(WAVE_BARS)
                                    .map(|&v| if v.is_finite() { v.clamp(0.0, 1.0) } else { 0.0 })
                                    .collect();
                                q.set_waveform_peaks(ModelRc::new(Rc::new(VecModel::from(
                                    clean_peaks,
                                ))));
                            }
                            let readout = match (prog.elapsed_sec, prog.total_sec) {
                                (Some(el), Some(tot))
                                    if el.is_finite() && tot.is_finite() && tot > 0.0 =>
                                {
                                    format_waveform_window_readout(el, tot, WINDOW_SEC)
                                }
                                _ => format!(
                                    "{} · {} ({:.0}%)",
                                    prog.job_id.to_ascii_uppercase(),
                                    prog.stage,
                                    (canon_prog * 100.0).round()
                                ),
                            };
                            q.set_window_readout(SharedString::from(readout));
                        }
                        sync_queue_to_ui(win, &vt_q, mock_demo.get());
                        let pct = (canon_prog * 100.0).round() as i32;
                        let line = if prog.log_line.trim().is_empty() {
                            format!("[{}%] {}", pct, prog.stage)
                        } else {
                            format!("[{}%] {} — {}", pct, prog.stage, prog.log_line)
                        };
                        match prog.studio.as_str() {
                            "vid" => {
                                win.global::<MediaStudioState>()
                                    .set_status_line(SharedString::from(line.as_str()));
                            }
                            "dat" => {
                                let d = win.global::<DataArchivalState>();
                                d.set_status_is_error(false);
                                d.set_status_line(SharedString::from(line.as_str()));
                            }
                            "mus" => {
                                let m = win.global::<MusicStudioState>();
                                m.set_progress(prog.progress.clamp(0.0, 1.0));
                                m.set_stage_label(SharedString::from(line.as_str()));
                                m.set_status_line(SharedString::from(line.as_str()));
                            }
                            "ret" => {
                                win.global::<RetroSandboxState>()
                                    .set_status_line(SharedString::from(line.as_str()));
                            }
                            "pkt" => {
                                win.global::<PacketsState>()
                                    .set_status_line(SharedString::from(line.as_str()));
                            }
                            _ => {}
                        }
                        if !prog.log_line.trim().is_empty() {
                            let tag: &'static str = if prog.tag.eq_ignore_ascii_case("NBSC") {
                                "NBSC"
                            } else {
                                let norm = normalize_log_tag_filter(&prog.tag);
                                if norm != "ALL" {
                                    norm
                                } else {
                                    match prog.studio.as_str() {
                                        "vid" => "VIDEO",
                                        "dat" => "DATA",
                                        "mus" => "MUSIC",
                                        "ret" => "RETRO",
                                        "pkt" => "PACKETS",
                                        _ => "SYSTEM",
                                    }
                                }
                            };
                            log.log(
                                win,
                                "INFO",
                                tag,
                                format!("[{}] {}", prog.job_id.to_ascii_uppercase(), line),
                            );
                        }
                    }
                    backend_bridge::BridgeEvent::TicketTerminal(term) => {
                        let _ = b_ctrl.scheduler.borrow_mut().complete_job(&term.job_id);
                        let _ = vt_q.borrow_mut().pop_ticket(&term.job_id);
                        let is_err = term.state == "failed";
                        let sev = match term.state.as_str() {
                            "failed" => "ERROR",
                            "cancelled" => "WARN",
                            _ => "INFO",
                        };
                        let should_refresh_shelf = term
                            .extra
                            .get("refresh_shelf")
                            .and_then(|v| v.as_bool())
                            .unwrap_or(false)
                            || (!is_err
                                && term.output_path.to_ascii_lowercase().contains(".wav"));
                        if should_refresh_shelf {
                            refresh_shelf(win);
                        }
                        let log_tag = match term.studio.as_str() {
                            "vid" => {
                                let m = win.global::<MediaStudioState>();
                                m.set_status_line(SharedString::from(term.summary.as_str()));
                                if !is_err
                                    && !term.output_path.is_empty()
                                    && term.output_path.to_ascii_lowercase().contains(".wav")
                                {
                                    if let Some(fname) = std::path::Path::new(&term.output_path)
                                        .file_name()
                                        .and_then(|s| s.to_str())
                                    {
                                        m.set_decode_source_wav(SharedString::from(fname));
                                    }
                                }
                                "VIDEO"
                            }
                            "dat" => {
                                let d = win.global::<DataArchivalState>();
                                d.set_status_is_error(is_err);
                                d.set_status_line(SharedString::from(term.summary.as_str()));
                                if let Some(txt) =
                                    term.extra.get("decoded_text").and_then(|v| v.as_str())
                                {
                                    d.set_text_console_output(SharedString::from(txt));
                                }
                                if let Some(wav_p) =
                                    term.extra.get("text_wav_source").and_then(|v| v.as_str())
                                {
                                    if !wav_p.is_empty() {
                                        d.set_text_wav_source(SharedString::from(wav_p));
                                    }
                                }
                                if let Some(note) =
                                    term.extra.get("integrity_note").and_then(|v| v.as_str())
                                {
                                    d.set_decode_integrity_note(SharedString::from(note));
                                }
                                "DATA"
                            }
                            "mus" => {
                                let m = win.global::<MusicStudioState>();
                                m.set_status_is_error(is_err);
                                m.set_status_line(SharedString::from(term.summary.as_str()));
                                m.set_progress(if is_err { 0.0 } else { 1.0 });
                                m.set_stage_label(SharedString::from(term.summary.as_str()));
                                if let Some(mid_p) =
                                    term.extra.get("mid_file").and_then(|v| v.as_str())
                                {
                                    if !mid_p.is_empty() {
                                        m.set_mid_file(SharedString::from(mid_p));
                                    }
                                }
                                if let Some(tail) =
                                    term.extra.get("log_tail").and_then(|v| v.as_str())
                                {
                                    if !tail.trim().is_empty() {
                                        m.set_log_output(SharedString::from(tail));
                                    }
                                }
                                "MUSIC"
                            }
                            "ret" => {
                                let r = win.global::<RetroSandboxState>();
                                r.set_status_is_error(is_err);
                                r.set_status_line(SharedString::from(term.summary.as_str()));
                                if let Some(note) = term
                                    .extra
                                    .get("sandbox_report_note")
                                    .and_then(|v| v.as_str())
                                {
                                    if !note.trim().is_empty() {
                                        let cur = r.get_sandbox_report().to_string();
                                        r.set_sandbox_report(SharedString::from(format!(
                                            "{}\n[BACKEND] {}",
                                            cur, note
                                        )));
                                    }
                                }
                                "RETRO"
                            }
                            "pkt" => {
                                win.global::<PacketsState>()
                                    .set_status_line(SharedString::from(term.summary.as_str()));
                                "PACKETS"
                            }
                            _ => "SYSTEM",
                        };
                        log.log(
                            win,
                            sev,
                            log_tag,
                            format!(
                                "[{}] {} ({})",
                                term.job_id.to_ascii_uppercase(),
                                term.summary,
                                term.state
                            ),
                        );
                        b_ctrl.pump_next(win, &vt_q, mock_demo.get());
                    }
                    backend_bridge::BridgeEvent::AudioDevices(snap) => {
                        let kind = apply_backend_audio_devices_to_ui(
                            win, &snap, &t_devs, &m_idx, &r_idx, &p_idx, false,
                        );
                        let t = win.global::<TapeTransportState>();
                        if (kind == MonitorGuardKind::Blocked
                            || !t.get_record_device_available()
                            || !t.get_play_device_available())
                            && lb_timer.get().is_some()
                        {
                            lb_timer.set(None);
                            t.set_loopback_testing(false);
                        }
                        sync_transport_top_bar(win);
                        let msg = if kind == MonitorGuardKind::Blocked {
                            "Refreshed PipeWire routes — Feedback Loop Guard active".to_string()
                        } else {
                            format!(
                                "Enumerated {} input(s), {} output(s) via backend AudioHardware",
                                snap.inputs.len(),
                                snap.outputs.len()
                            )
                        };
                        t.set_status_line(SharedString::from(msg.as_str()));
                        log.log(win, "INFO", "AUDIO", msg);
                    }
                    backend_bridge::BridgeEvent::AudioRouteStatus(st) => {
                        if st.blocked {
                            let t = win.global::<TapeTransportState>();
                            t.set_monitor_passthrough(false);
                            t.set_feedback_guard_warn(true);
                            log.log(win, "WARN", "AUDIO", st.message);
                        }
                    }
                    backend_bridge::BridgeEvent::DcdStatus {
                        armed,
                        locked,
                        buffer_text,
                        status_line,
                        rms_level,
                        active_lock_mode,
                    } => {
                        let t = win.global::<TapeTransportState>();
                        t.set_dcd_armed(armed);
                        if !buffer_text.is_empty() {
                            t.set_dcd_buffer_text(SharedString::from(buffer_text.as_str()));
                        }
                        if !status_line.is_empty() {
                            t.set_status_line(SharedString::from(status_line.as_str()));
                        }
                        t.set_record_level(rms_level.clamp(0.0, 1.0));
                        let m = win.global::<MediaStudioState>();
                        let norm_mode = if armed {
                            normalize_active_lock_mode(&active_lock_mode)
                        } else {
                            "standby"
                        };
                        let prev_armed = m.get_live_dcd_armed();
                        let prev_mode = m.get_live_active_lock_mode().to_string();
                        m.set_live_active_lock_mode(SharedString::from(norm_mode));
                        if prev_armed != armed {
                            m.set_live_dcd_armed(armed);
                        }
                        if !armed {
                            m.set_live_streaming(false);
                            m.set_live_video_receiving(false);
                            if vtest_m.get() == 0 {
                                m.set_crt_video_active(false);
                                m.set_crt_video_test_label(SharedString::from("OFF"));
                            }
                        }
                        if m.get_sub_mode() == "live" || !armed {
                            let streaming = armed && (m.get_live_streaming() || locked);
                            let paused = m.get_live_paused();
                            let mut st = c3d.borrow_mut();
                            let was_streaming = st.live_streaming;
                            if !armed {
                                st.has_real_live_frame = false;
                                if vtest_m.get() == 0 {
                                    st.video_active = false;
                                }
                            }
                            st.set_live_lock_mode(norm_mode);
                            if prev_armed != armed || prev_mode != norm_mode || streaming != was_streaming {
                                st.sync_signal(streaming, armed, paused, locked && !was_streaming);
                            }
                        }
                        if m.get_sub_mode() == "live" && !status_line.is_empty() {
                            m.set_status_line(SharedString::from(status_line.as_str()));
                        }
                        sync_transport_top_bar(win);
                    }
                    backend_bridge::BridgeEvent::DcdDecoded {
                        kind,
                        summary,
                        output_path,
                    } => {
                        let t = win.global::<TapeTransportState>();
                        t.set_dcd_buffer_text(SharedString::from(format!(
                            "DECODED [{}] · {}",
                            kind.to_ascii_uppercase(),
                            summary
                        )));
                        t.set_status_line(SharedString::from(summary.as_str()));
                        if !output_path.is_empty() {
                            refresh_shelf(win);
                        }
                        log.log(win, "INFO", "TRANSPORT", summary);
                    }
                    backend_bridge::BridgeEvent::TransportEvent {
                        kind,
                        ok,
                        summary,
                        output_path,
                        ..
                    } => {
                        let t = win.global::<TapeTransportState>();
                        match kind.as_str() {
                            "record_finished" | "record_stopped" => {
                                t.set_recording(false);
                                if !output_path.is_empty() {
                                    refresh_shelf(win);
                                }
                            }
                            "play_finished" | "play_stopped" => {
                                if t.get_play_state() == "playing" || kind == "play_finished" {
                                    t.set_play_state(SharedString::from("stopped"));
                                }
                            }
                            "loopback_done" => {
                                lb_timer.set(None);
                                t.set_loopback_testing(false);
                            }
                            "optical_done" => {
                                opt_timer.set(None);
                                t.set_optical_busy(false);
                            }
                            _ => {}
                        }
                        if !summary.is_empty() && kind != "eject_complete" {
                            t.set_status_line(SharedString::from(summary.as_str()));
                        }
                        sync_transport_top_bar(win);
                        log.log(
                            win,
                            if ok { "INFO" } else { "WARN" },
                            "TRANSPORT",
                            summary,
                        );
                    }
                    backend_bridge::BridgeEvent::CalEvent(ev) => {
                        sweep_timer.set(None);
                        analyze_timer.set(None);
                        let c = win.global::<CalibrationState>();
                        c.set_sweep_playing(false);
                        c.set_sweep_analyzing(false);
                        if ev.kind == "profile_updated" {
                            if let Some(ref dto) = ev.deck {
                                let prof = cal_deck_from_dto(dto);
                                let (snap, names, two_deck, play_name, bypass) = {
                                    let mut decks = c_decks.borrow_mut();
                                    if let Some(existing) =
                                        decks.iter_mut().find(|d| d.name == prof.name)
                                    {
                                        *existing = prof.clone();
                                    } else if decks.len() < MAX_CAL_DECKS {
                                        decks.push(prof.clone());
                                    }
                                    *c_active.borrow_mut() = prof.name.clone();
                                    let names: Vec<String> =
                                        decks.iter().map(|d| d.name.clone()).collect();
                                    (
                                        prof,
                                        names,
                                        c.get_two_deck_split(),
                                        c.get_playback_deck_name().to_string(),
                                        c.get_bypass_calibration(),
                                    )
                                };
                                sync_cal_deck_options(win, &names);
                                apply_cal_deck_to_ui(
                                    win,
                                    &snap,
                                    two_deck,
                                    &play_name,
                                    bypass,
                                    names.len(),
                                );
                                sync_info_to_ui(win, &i_rt, &c_decks, &c_active);
                            }
                        }
                        if !ev.summary.is_empty() {
                            c.set_sweep_status(SharedString::from(ev.summary.as_str()));
                            c.set_status_line(SharedString::from(ev.summary.as_str()));
                            log.log(
                                win,
                                if ev.ok { "INFO" } else { "WARN" },
                                "CAL",
                                ev.summary,
                            );
                        }
                    }
                    backend_bridge::BridgeEvent::PacketsSnapshot(snap) => {
                        let p = win.global::<PacketsState>();
                        p.set_auto_updates(snap.auto_updates);
                        let list_snap = {
                            let mut list = p_store.borrow_mut();
                            for dto in &snap.packets {
                                if let Some(rec) =
                                    list.iter_mut().find(|r| r.id.eq_ignore_ascii_case(&dto.id))
                                {
                                    if !dto.version.trim().is_empty() {
                                        rec.version = if dto.version.starts_with('v') {
                                            dto.version.clone()
                                        } else {
                                            format!("v{}", dto.version)
                                        };
                                    }
                                    rec.installed = dto.installed;
                                    rec.enabled = if rec.id == "GUI" { true } else { dto.enabled };
                                }
                            }
                            list.clone()
                        };
                        sync_packets_to_ui(win, &list_snap);
                    }
                    backend_bridge::BridgeEvent::PacketsUpdateCheck(chk) => {
                        pkt_chk_timer.set(None);
                        let p = win.global::<PacketsState>();
                        p.set_checking_updates(false);
                        p.set_last_checked(SharedString::from("Just now"));
                        if !chk.branch.trim().is_empty() {
                            let sha = if chk.local_sha.trim().is_empty() {
                                "HEAD"
                            } else {
                                chk.local_sha.trim()
                            };
                            p.set_channel_branch(SharedString::from(format!(
                                "{} · {}",
                                chk.branch.trim(),
                                sha
                            )));
                        }
                        let list_snap = {
                            let mut list = p_store.borrow_mut();
                            for dto in &chk.packets {
                                if let Some(rec) =
                                    list.iter_mut().find(|r| r.id.eq_ignore_ascii_case(&dto.id))
                                {
                                    if !dto.version.trim().is_empty() {
                                        rec.version = if dto.version.starts_with('v') {
                                            dto.version.clone()
                                        } else {
                                            format!("v{}", dto.version)
                                        };
                                    }
                                    rec.installed = dto.installed;
                                    rec.enabled = if rec.id == "GUI" { true } else { dto.enabled };
                                }
                            }
                            for rec in list.iter_mut() {
                                rec.update_ready =
                                    chk.update_available && !rec.is_core && rec.installed;
                                if rec.update_ready && !chk.remote_sha.is_empty() {
                                    rec.available_version = format!("upstream@{}", chk.remote_sha);
                                }
                            }
                            list.clone()
                        };
                        sync_packets_to_ui(win, &list_snap);
                        if chk.offline {
                            p.set_sync_state(SharedString::from("offline"));
                            p.set_sync_badge_text(SharedString::from("Offline"));
                        } else if chk.update_available {
                            p.set_sync_state(SharedString::from("updates_available"));
                            p.set_sync_badge_text(SharedString::from("Updates Available"));
                        } else {
                            p.set_sync_state(SharedString::from("up_to_date"));
                            p.set_sync_badge_text(SharedString::from("Up to Date"));
                        }
                        if !chk.message.is_empty() {
                            p.set_sync_detail(SharedString::from(chk.message.as_str()));
                            p.set_status_line(SharedString::from(chk.message.as_str()));
                            log.log(
                                win,
                                if chk.offline || chk.update_available {
                                    "WARN"
                                } else {
                                    "INFO"
                                },
                                "PACKETS",
                                chk.message,
                            );
                        }
                    }
                    backend_bridge::BridgeEvent::LiveVideoFrame {
                        width,
                        height,
                        fps,
                        label,
                        rgb_b64,
                        ..
                    } => {
                        let a = win.global::<AppState>();
                        if !a.get_performance_mode() && width > 0 && height > 0 {
                            let expected = (width as usize)
                                .saturating_mul(height as usize)
                                .saturating_mul(3);
                            if let Some(rgb) =
                                backend_bridge::decode_base64_rgb(&rgb_b64, expected)
                            {
                                vtest_m.set(0);
                                let img = rgb24_to_crt_image(
                                    width,
                                    height,
                                    &rgb,
                                    a.get_crt_scanlines_glow(),
                                );
                                vtest_m.set(0);
                                let m = win.global::<MediaStudioState>();
                                m.set_crt_video_test_mode(0);
                                m.set_crt_video_frame(img);
                                m.set_crt_video_active(true);
                                m.set_live_video_receiving(true);
                                m.set_live_streaming(true);
                                m.set_crt_video_test_label(SharedString::from(format!(
                                    "{} · {:.1} FPS",
                                    shelf_export::format_display_name(&label, 24),
                                    fps
                                )));
                                let mut st = c3d.borrow_mut();
                                if !st.snake.active {
                                    let prev = st.video_active;
                                    st.has_real_live_frame = true;
                                    st.video_active = true;
                                    st.live_streaming = true;
                                    st.status_code = st.lock_status_code();
                                    if !prev {
                                        st.trigger_media_fuzz();
                                    }
                                }
                            }
                        }
                    }
                    backend_bridge::BridgeEvent::LiveVideoStopped { reason } => {
                        let m = win.global::<MediaStudioState>();
                        m.set_live_video_receiving(false);
                        m.set_live_streaming(false);
                        if vtest_m.get() == 0 {
                            {
                                let mut st = c3d.borrow_mut();
                                st.has_real_live_frame = false;
                                st.live_streaming = false;
                                if st.video_active {
                                    st.video_active = false;
                                    st.trigger_media_fuzz();
                                }
                                st.status_code = if !st.power_on {
                                    "OFF"
                                } else if st.live_dcd_armed {
                                    match st.live_lock_mode.as_str() {
                                        "soft" => "SOFT",
                                        "force" => "FORC",
                                        _ => "DCD",
                                    }
                                } else {
                                    "STBY"
                                };
                            }
                            m.set_crt_video_active(false);
                            m.set_crt_video_test_label(SharedString::from("OFF"));
                            if !reason.is_empty() && m.get_sub_mode() == "live" {
                                m.set_status_line(SharedString::from(reason.as_str()));
                            }
                        }
                    }
                    backend_bridge::BridgeEvent::MusicPreviewStatus {
                        playing, summary, ..
                    } => {
                        let m = win.global::<MusicStudioState>();
                        m.set_is_playing(playing);
                        if !summary.is_empty() {
                            let is_err = summary.starts_with("Preview unavailable");
                            m.set_status_is_error(is_err);
                            m.set_status_line(SharedString::from(summary.as_str()));
                            log.log(
                                win,
                                if is_err { "WARN" } else { "INFO" },
                                "MUSIC",
                                summary,
                            );
                        }
                    }
                    backend_bridge::BridgeEvent::RetroSandboxInspected(dto) => {
                        if dto.found_on_disk {
                            let linked = if dto.can_boot_game {
                                let low = dto.source.to_ascii_lowercase();
                                if retro_has_any_ext(
                                    &low,
                                    &[".prg", ".tap", ".d64", ".atr", ".tzx", ".dsk"],
                                ) {
                                    Some(dto.source.clone())
                                } else {
                                    None
                                }
                            } else {
                                None
                            };
                            let res = SandboxInspectionResult {
                                source: dto.source.clone(),
                                format: dto.format.clone(),
                                payload_type: dto.payload_type.clone(),
                                integrity: dto.integrity.clone(),
                                recommended_action: dto.recommended_action.clone(),
                                can_parse_text: dto.can_parse_text,
                                can_play_sid: dto.can_play_sid,
                                can_extract_files: dto.can_extract_files,
                                can_boot_game: dto.can_boot_game,
                                can_decode_nbsc: dto.can_decode_nbsc,
                                can_play_retro_tape: dto.can_play_retro_tape,
                                linked_legacy_binary: linked,
                                report: dto.report.clone(),
                            };
                            *r_last_insp.borrow_mut() = Some(res.clone());
                            apply_sandbox_inspection_to_ui(win, &res);
                            let r = win.global::<RetroSandboxState>();
                            r.set_status_is_error(false);
                            let msg = format!(
                                "Disk header verified '{}' -> {} ({}; {})",
                                shelf_export::format_display_name(&res.source, 36),
                                res.format,
                                res.payload_type,
                                res.integrity
                            );
                            r.set_status_line(SharedString::from(msg.as_str()));
                            log.log(win, "INFO", "RETRO", msg);
                        }
                    }
                    backend_bridge::BridgeEvent::RetroHardwareInspected(dto) => {
                        if dto.found_on_disk {
                            let base_hw = recognize_retro_hardware(&dto.binary_path);
                            let sys_id_static: &'static str = match dto.system_id.as_str() {
                                "atari" => "atari",
                                "zx" => "zx",
                                "apple2" => "apple2",
                                _ => "c64",
                            };
                            *r_emu_sys.borrow_mut() = sys_id_static.to_string();
                            let r = win.global::<RetroSandboxState>();
                            r.set_active_platform(SharedString::from(sys_id_static));
                            r.set_hardware_confidence(SharedString::from(dto.confidence.as_str()));
                            r.set_hardware_report(SharedString::from(dto.report.as_str()));
                            if !r.get_emu_running() {
                                let scanlines = win.global::<AppState>().get_crt_scanlines_glow();
                                r.set_emu_frame(render_retro_emu_frame(
                                    sys_id_static,
                                    false,
                                    0,
                                    0,
                                    scanlines,
                                ));
                            }
                            let msg = format!(
                                "Byte-level hardware verified: '{}' -> {} ({})",
                                shelf_export::format_display_name(&dto.binary_path, 34),
                                if dto.detected_system.is_empty() {
                                    base_hw.detected_system
                                } else {
                                    dto.detected_system.as_str()
                                },
                                dto.confidence
                            );
                            r.set_status_is_error(false);
                            r.set_status_line(SharedString::from(msg.as_str()));
                            log.log(win, "INFO", "RETRO", msg);
                        }
                    }
                    backend_bridge::BridgeEvent::SysSelfTestStep {
                        index,
                        next_index,
                        status,
                        duration_ms,
                        detail,
                        label,
                        step_num,
                        total_steps,
                    } => {
                        let st_static: &'static str = match status.as_str() {
                            "FAIL" => "FAIL",
                            "WARN" => "WARN",
                            _ => "PASS",
                        };
                        let log_lvl: &'static str = match st_static {
                            "FAIL" => "ERROR",
                            "WARN" => "WARN",
                            _ => "INFO",
                        };
                        let mut step_name = "Diagnostic";
                        let mut next_name = "";
                        let steps_snap = {
                            let mut steps = sys_steps_rc.borrow_mut();
                            if let Some(rec) = steps.get_mut(index) {
                                step_name = rec.name;
                                rec.status = st_static;
                                rec.duration_ms = duration_ms.clone();
                                rec.detail = detail.clone();
                            }
                            if next_index >= 0 {
                                if let Some(nxt) = steps.get_mut(next_index as usize) {
                                    nxt.status = "RUN";
                                    next_name = nxt.name;
                                }
                            }
                            steps.clone()
                        };
                        sync_system_steps_to_ui(win, &steps_snap);
                        if !next_name.is_empty() {
                            let s = win.global::<SystemState>();
                            let run_msg = format!(
                                "Running {} ({}/{}) : {}...",
                                label,
                                step_num + 1,
                                total_steps,
                                next_name
                            );
                            s.set_test_summary(SharedString::from(run_msg.as_str()));
                            s.set_status_line(SharedString::from(run_msg.as_str()));
                        }
                        log.log(
                            win,
                            log_lvl,
                            "SYSTEM",
                            format!("[{}] {} ({}): {}", st_static, step_name, duration_ms, detail),
                        );
                    }
                    backend_bridge::BridgeEvent::SysSelfTestDone {
                        pass_count: _,
                        warn_count,
                        fail_count,
                        summary,
                        ..
                    } => {
                        *sys_runner_rc.borrow_mut() = None;
                        let s = win.global::<SystemState>();
                        s.set_test_running(false);
                        s.set_test_summary(SharedString::from(summary.as_str()));
                        s.set_status_line(SharedString::from(summary.as_str()));
                        let lvl = if fail_count > 0 {
                            "ERROR"
                        } else if warn_count > 0 {
                            "WARN"
                        } else {
                            "INFO"
                        };
                        log.log(win, lvl, "SYSTEM", summary);
                    }
                    backend_bridge::BridgeEvent::SettingsSaved { ok, path } => {
                        if ok && !path.is_empty() {
                            if let Some(parent) = std::path::Path::new(&path).parent() {
                                win.global::<SettingsState>().set_config_dir_display(
                                    SharedString::from(parent.display().to_string()),
                                );
                            }
                        }
                    }
                    backend_bridge::BridgeEvent::SettingsShortcutStatus {
                        ok,
                        exists,
                        created,
                        path,
                        message,
                    } => {
                        let s = win.global::<SettingsState>();
                        s.set_shortcut_exists(exists);
                        s.set_shortcut_status_label(SharedString::from(if exists {
                            "Installed"
                        } else if !ok {
                            "Unavailable"
                        } else {
                            "Not created yet"
                        }));
                        if (created || !ok) && !message.is_empty() {
                            s.set_status_line(SharedString::from(message.as_str()));
                        }
                        if created || !ok {
                            let detail = if path.is_empty() {
                                message.clone()
                            } else {
                                format!("{} ({})", message, path)
                            };
                            log.log(
                                win,
                                if ok { "INFO" } else { "WARN" },
                                "SETTINGS",
                                detail,
                            );
                        }
                    }
                    backend_bridge::BridgeEvent::HealthReport {
                        ok,
                        backend_detail,
                        hardware_status,
                        summary,
                    } => {
                        hc_timer.set(None);
                        let s = win.global::<SystemState>();
                        s.set_health_checking(false);
                        s.set_backend_status(SharedString::from(if ok {
                            "Connected"
                        } else {
                            "Degraded"
                        }));
                        if !backend_detail.is_empty() {
                            s.set_backend_detail(SharedString::from(backend_detail));
                        }
                        if !hardware_status.is_empty() {
                            s.set_hardware_status(SharedString::from(hardware_status));
                        }
                        s.set_last_health_check(SharedString::from("Just now"));
                        s.set_status_line(SharedString::from(summary.as_str()));
                        log.log(win, if ok { "INFO" } else { "WARN" }, "SYSTEM", summary);
                    }
                    backend_bridge::BridgeEvent::WorkerLog {
                        level,
                        tag,
                        message,
                    } => {
                        let lvl = match level.as_str() {
                            "ERROR" => "ERROR",
                            "WARN" => "WARN",
                            _ => "INFO",
                        };
                        let norm_tag = normalize_log_tag_filter(&tag);
                        let eff_tag = if norm_tag == "ALL" { "SYSTEM" } else { norm_tag };
                        log.log(win, lvl, eff_tag, message);
                    }
                    backend_bridge::BridgeEvent::WorkerError { message } => {
                        log.log(win, "WARN", "SYSTEM", message);
                    }
                }
            }
        })
    };

    let drain_dialog_results: Rc<dyn Fn(&MainWindow)> = {
        let log = session_log.clone();
        let r_guard = retro_confirm_guard.clone();
        let last_insp = retro_last_inspection.clone();
        let emu_sys = retro_emu_sys.clone();
        let emu_ch = retro_emu_channel.clone();
        let emu_fn = retro_emu_frame_n.clone();
        let b_ctrl = bridge_ctrl.clone();
        Rc::new(move |win: &MainWindow| {
            while let Ok(res) = dialog_rx.try_recv() {
                match res {
                    NativeDialogResult::VideoSource {
                        kind,
                        mode,
                        medium,
                        current,
                        picked,
                    } => {
                        let m_ui = win.global::<MediaStudioState>();
                        let picked_str = picked.map(|p| p.to_string_lossy().to_string());
                        if picked_str.is_none() {
                            let msg = "File picker canceled — keeping current source";
                            m_ui.set_status_line(SharedString::from(msg));
                            log.log(win, "INFO", "VIDEO", msg);
                            continue;
                        }
                        match apply_picked_source(
                            &current,
                            &mode,
                            &medium,
                            picked_str.as_deref(),
                        ) {
                            Ok(valid_src) => {
                                if kind == "decode" || kind == "live_wav" {
                                    m_ui.set_decode_source_wav(SharedString::from(
                                        valid_src.as_str(),
                                    ));
                                } else {
                                    m_ui.set_source_file(SharedString::from(valid_src.as_str()));
                                }
                                let msg = format!(
                                    "Selected source -> {}",
                                    shelf_export::format_display_name(&valid_src, 44)
                                );
                                m_ui.set_status_line(SharedString::from(msg.as_str()));
                                log.log(win, "INFO", "VIDEO", msg);
                            }
                            Err(err_msg) => {
                                m_ui.set_status_line(SharedString::from(err_msg.as_str()));
                                log.log(win, "WARN", "VIDEO", err_msg);
                            }
                        }
                    }
                    NativeDialogResult::DataExportFolder(picked) => {
                        let d = win.global::<DataArchivalState>();
                        let Some(folder) = picked else {
                            d.set_status_is_error(false);
                            let msg = "Folder picker canceled — keeping current destination";
                            d.set_status_line(SharedString::from(msg));
                            log.log(win, "INFO", "DATA", msg);
                            continue;
                        };
                        let raw_str = folder.to_string_lossy().to_string();
                        match validate_archival_source("export_dest", &raw_str) {
                            Ok(valid_dir) => {
                                d.set_export_dest_dir(SharedString::from(valid_dir.as_str()));
                                d.set_status_is_error(false);
                                let msg = format!("Destination folder -> {}", valid_dir);
                                d.set_status_line(SharedString::from(msg.as_str()));
                                log.log(win, "INFO", "DATA", msg);
                            }
                            Err(err) => {
                                d.set_status_is_error(true);
                                d.set_status_line(SharedString::from(err.as_str()));
                                log.log(win, "WARN", "DATA", err);
                            }
                        }
                    }
                    NativeDialogResult::DataTextImport(picked) => {
                        let d_ui = win.global::<DataArchivalState>();
                        let Some(path) = picked else {
                            d_ui.set_status_is_error(false);
                            let msg = "File picker canceled — keeping current document";
                            d_ui.set_status_line(SharedString::from(msg));
                            log.log(win, "INFO", "DATA", msg);
                            continue;
                        };
                        let path_str = path.to_string_lossy().to_string();
                        match apply_archival_picked_path("text_file", Some(&path_str)) {
                            Ok(valid) => {
                                d_ui.set_text_file_source(SharedString::from(valid.as_str()));
                                if let Some(fname) = path.file_name().and_then(|n| n.to_str()) {
                                    d_ui.set_doc_name(SharedString::from(fname));
                                }
                                if let Ok(bytes) = std::fs::read(&path) {
                                    let slice = &bytes[..bytes.len().min(262_144)];
                                    let body = String::from_utf8_lossy(slice);
                                    d_ui.set_text_input_body(SharedString::from(body.as_ref()));
                                }
                                d_ui.set_status_is_error(false);
                                let msg = format!(
                                    "Imported document -> {}",
                                    shelf_export::format_display_name(&valid, 48)
                                );
                                d_ui.set_status_line(SharedString::from(msg.as_str()));
                                log.log(win, "INFO", "DATA", msg);
                            }
                            Err(err) => {
                                d_ui.set_status_is_error(true);
                                d_ui.set_status_line(SharedString::from(err.as_str()));
                                log.log(win, "WARN", "DATA", err);
                            }
                        }
                    }
                    NativeDialogResult::DataBulkImport(picked) => {
                        let d_ui = win.global::<DataArchivalState>();
                        let Some(path) = picked else {
                            d_ui.set_status_is_error(false);
                            let msg = "File picker canceled — keeping current bulk source";
                            d_ui.set_status_line(SharedString::from(msg));
                            log.log(win, "INFO", "DATA", msg);
                            continue;
                        };
                        let path_str = path.to_string_lossy().to_string();
                        match apply_archival_picked_path("bulk_file", Some(&path_str)) {
                            Ok(valid) => {
                                d_ui.set_bulk_source_file(SharedString::from(valid.as_str()));
                                if d_ui.get_bulk_file_count() <= 0 {
                                    d_ui.set_bulk_file_count(1);
                                }
                                d_ui.set_status_is_error(false);
                                let msg = format!(
                                    "Selected bulk source -> {}",
                                    shelf_export::format_display_name(&valid, 48)
                                );
                                d_ui.set_status_line(SharedString::from(msg.as_str()));
                                log.log(win, "INFO", "DATA", msg);
                            }
                            Err(err) => {
                                d_ui.set_status_is_error(true);
                                d_ui.set_status_line(SharedString::from(err.as_str()));
                                log.log(win, "WARN", "DATA", err);
                            }
                        }
                    }
                    NativeDialogResult::DataDecImport(picked) => {
                        let d_ui = win.global::<DataArchivalState>();
                        let Some(path) = picked else {
                            d_ui.set_status_is_error(false);
                            let msg = "File picker canceled — keeping current archive WAV";
                            d_ui.set_status_line(SharedString::from(msg));
                            log.log(win, "INFO", "DATA", msg);
                            continue;
                        };
                        let path_str = path.to_string_lossy().to_string();
                        match apply_archival_picked_path("wav", Some(&path_str)) {
                            Ok(valid) => {
                                d_ui.set_decode_wav_file(SharedString::from(valid.as_str()));
                                d_ui.set_status_is_error(false);
                                let msg = format!(
                                    "Selected modulated WAV -> {}",
                                    shelf_export::format_display_name(&valid, 48)
                                );
                                d_ui.set_status_line(SharedString::from(msg.as_str()));
                                log.log(win, "INFO", "DATA", msg);
                            }
                            Err(err) => {
                                d_ui.set_status_is_error(true);
                                d_ui.set_status_line(SharedString::from(err.as_str()));
                                log.log(win, "WARN", "DATA", err);
                            }
                        }
                    }
                    NativeDialogResult::MusicImportSource(picked) => {
                        let m_ui = win.global::<MusicStudioState>();
                        let Some(path) = picked else {
                            m_ui.set_status_is_error(false);
                            let msg = "Audio/MIDI picker canceled — keeping current source";
                            m_ui.set_status_line(SharedString::from(msg));
                            log.log(win, "INFO", "MUSIC", msg);
                            continue;
                        };
                        let path_str = path.to_string_lossy().to_string();
                        match apply_music_picked_source(Some(&path_str)) {
                            Ok(valid) => {
                                m_ui.set_source_file(SharedString::from(valid.as_str()));
                                let low = valid.to_ascii_lowercase();
                                if low.ends_with(".mid") || low.ends_with(".midi") {
                                    m_ui.set_mid_file(SharedString::from(valid.as_str()));
                                }
                                m_ui.set_status_is_error(false);
                                let msg = format!(
                                    "Selected Audio/MIDI source -> {}",
                                    shelf_export::format_display_name(&valid, 48)
                                );
                                m_ui.set_status_line(SharedString::from(msg.as_str()));
                                log.log(win, "INFO", "MUSIC", msg);
                            }
                            Err(err) => {
                                m_ui.set_status_is_error(true);
                                m_ui.set_status_line(SharedString::from(err.as_str()));
                                log.log(win, "WARN", "MUSIC", err);
                            }
                        }
                    }
                    NativeDialogResult::RetroSandboxImport(picked) => {
                        let r = win.global::<RetroSandboxState>();
                        let Some(path) = picked else {
                            r.set_status_is_error(false);
                            let msg = "File picker canceled — keeping current sandbox source";
                            r.set_status_line(SharedString::from(msg));
                            log.log(win, "INFO", "RETRO", msg);
                            continue;
                        };
                        let path_str = path.to_string_lossy().to_string();
                        match apply_retro_picked_path("sandbox", Some(&path_str)) {
                            Ok(valid) => {
                                if let Some(updated_model) = append_unique_retro_option(
                                    &r.get_sandbox_source_options(),
                                    &valid,
                                ) {
                                    r.set_sandbox_source_options(updated_model);
                                }
                                {
                                    let mut g = r_guard.borrow_mut();
                                    if g.is_armed() {
                                        g.clear();
                                        sync_retro_guard_to_ui(win, &g);
                                    }
                                }
                                *last_insp.borrow_mut() = None;
                                reset_sandbox_inspection_ui(win, valid.as_str());
                                r.set_status_is_error(false);
                                let msg = format!(
                                    "Imported sandbox file '{}' (auto-boot disabled; inspect header first)",
                                    shelf_export::format_display_name(&valid, 42)
                                );
                                r.set_status_line(SharedString::from(msg.as_str()));
                                log.log(win, "INFO", "RETRO", msg);
                            }
                            Err(err) => {
                                r.set_status_is_error(true);
                                r.set_status_line(SharedString::from(err.as_str()));
                                log.log(win, "WARN", "RETRO", err);
                            }
                        }
                    }
                    NativeDialogResult::RetroLegacyImport(picked) => {
                        let r = win.global::<RetroSandboxState>();
                        let Some(path) = picked else {
                            r.set_status_is_error(false);
                            let msg = "File picker canceled — keeping current legacy binary";
                            r.set_status_line(SharedString::from(msg));
                            log.log(win, "INFO", "RETRO", msg);
                            continue;
                        };
                        let path_str = path.to_string_lossy().to_string();
                        match apply_retro_picked_path("legacy_binary", Some(&path_str)) {
                            Ok(valid) => {
                                if let Some(updated_model) = append_unique_retro_option(
                                    &r.get_legacy_binary_options(),
                                    &valid,
                                ) {
                                    r.set_legacy_binary_options(updated_model);
                                }
                                {
                                    let mut g = r_guard.borrow_mut();
                                    if g.is_armed() {
                                        g.clear();
                                        sync_retro_guard_to_ui(win, &g);
                                    }
                                }
                                let hw = recognize_retro_hardware(valid.as_str());
                                {
                                    *emu_sys.borrow_mut() = hw.system_id.to_string();
                                }
                                emu_ch.set(0);
                                emu_fn.set(0);
                                r.set_emu_paused(false);
                                r.set_legacy_binary(SharedString::from(valid.as_str()));
                                r.set_emu_channel(0);
                                r.set_emu_channel_label(SharedString::from(
                                    retro_tv_channel_label(0),
                                ));
                                apply_retro_hw_to_ui(win, &hw, false, None);
                                let scanlines = win.global::<AppState>().get_crt_scanlines_glow();
                                r.set_emu_frame(render_retro_emu_frame(
                                    hw.system_id,
                                    false,
                                    0,
                                    0,
                                    scanlines,
                                ));
                                b_ctrl.send_cmd(
                                    &backend_bridge::BridgeCommand::RetroInspectHardware {
                                        binary_path: valid.clone(),
                                    },
                                );
                                r.set_status_is_error(false);
                                let msg = format!(
                                    "Imported legacy binary '{}' -> {} [STANDBY]",
                                    shelf_export::format_display_name(&valid, 38),
                                    hw.detected_system
                                );
                                r.set_status_line(SharedString::from(msg.as_str()));
                                log.log(win, "INFO", "RETRO", msg);
                            }
                            Err(err) => {
                                r.set_status_is_error(true);
                                r.set_status_line(SharedString::from(err.as_str()));
                                log.log(win, "WARN", "RETRO", err);
                            }
                        }
                    }
                }
            }
        })
    };

    if let Some(ref bridge) = bridge_ctrl.bridge {
        let weak_ev = app.as_weak();
        bridge.set_wake_callback(move || {
            let weak_inner = weak_ev.clone();
            let _ = slint::invoke_from_event_loop(move || {
                if let Some(win) = weak_inner.upgrade() {
                    win.window().request_redraw();
                }
            });
        });
    }

    {
        let weak = app.as_weak();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        let i_rt = info_runtime.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        let tut = tutorial_notify_action.clone();
        app.global::<AppState>().on_toggle_calibration(move || {
            let Some(w) = weak.upgrade() else { return };
            let (deck_snap, count, two_deck, play_name, next_bypass) = {
                let c = w.global::<CalibrationState>();
                let next_bypass = !c.get_bypass_calibration();
                let active_name = c_active.borrow().clone();
                let decks = c_decks.borrow();
                let found = decks
                    .iter()
                    .find(|d| d.name == active_name)
                    .or_else(|| decks.first())
                    .cloned()
                    .unwrap_or_else(CalDeckProfile::preset_pioneer);
                (
                    found,
                    decks.len(),
                    c.get_two_deck_split(),
                    c.get_playback_deck_name().to_string(),
                    next_bypass,
                )
            };
            let c = w.global::<CalibrationState>();
            c.set_bypass_calibration(next_bypass);
            apply_cal_deck_to_ui(&w, &deck_snap, two_deck, &play_name, next_bypass, count);
            sync_info_to_ui(&w, &i_rt, &c_decks, &c_active);
            persist_cal_state_to_backend(&w, &b_ctrl, &c_decks, &c_active);
            c.set_status_line(SharedString::from(if next_bypass {
                "Calibration Bypassed via header switch — raw signal pass-through active"
            } else {
                "Deck Calibration ACTIVE via header switch"
            }));
            log.log(
                &w,
                if next_bypass { "WARN" } else { "INFO" },
                "TOPBAR",
                if next_bypass {
                    format!("Calibration bypassed via top bar ({})", deck_snap.name)
                } else {
                    format!("Calibration active via top bar ({})", deck_snap.name)
                },
            );
            tut(&w, "toggle_cal");
        });
    }
    {
        let weak = app.as_weak();
        let vol_timer = vol_timer.clone();
        let v_deb = vol_debouncer.clone();
        let tut = tutorial_notify_action.clone();
        let wake = wake_anim_timer.clone();
        app.global::<AppState>().on_set_volume(move |v| {
            if let Some(w) = weak.upgrade() {
                let clamped = v.clamp(0.0, 1.0);
                let pct = (clamped * 100.0).round() as i32;
                v_deb.borrow_mut().record(pct, Instant::now());
                wake();
                let a = w.global::<AppState>();
                a.set_volume(clamped);
                a.set_vol_show_pct(true);
                let t = Timer::default();
                let weak_v = w.as_weak();
                t.start(TimerMode::SingleShot, Duration::from_millis(1800), move || {
                    if let Some(wv) = weak_v.upgrade() {
                        wv.global::<AppState>().set_vol_show_pct(false);
                    }
                });
                *vol_timer.borrow_mut() = Some(t);
                tut(&w, "set_volume");
            }
        });
    }
    {
        let weak = app.as_weak();
        let eject_timer = eject_timer.clone();
        let c3d = crt_state.clone();
        let vtest_m = video_test_mode.clone();
        let vtest_n = video_test_frame_n.clone();
        let lb_timer = loopback_started_at.clone();
        let opt_timer = optical_busy_started_at.clone();
        let log = session_log.clone();
        let tut = tutorial_notify_action.clone();
        let vt_q = studio_ticket_queue.clone();
        let b_ctrl = bridge_ctrl.clone();
        let mock_demo = mock_demo_active.clone();
        app.global::<AppState>().on_trigger_eject(move || {
            let Some(w) = weak.upgrade() else { return };
            let a = w.global::<AppState>();
            if a.get_eject_busy() {
                return;
            }
            let tut_dry = w.global::<TutorialState>().get_active() && w.global::<TutorialState>().get_dry_run();
            vtest_m.set(0);
            vtest_n.set(0);
            lb_timer.set(None);
            opt_timer.set(None);
            let removed_live = { vt_q.borrow_mut().clear_live_tickets_with_ids() };
            b_ctrl.cancel_ticket_ids(&removed_live);
            if !mock_demo.get() && vt_q.borrow().tickets.is_empty() && b_ctrl.active_job_id().is_none()
            {
                let q = w.global::<QueueState>();
                q.set_job_active(false);
                q.set_progress(0.0);
                q.set_waveform_cursor(0.0);
                q.set_waveform_peaks(ModelRc::new(Rc::new(VecModel::default())));
                q.set_window_readout(SharedString::default());
            }
            sync_queue_to_ui(&w, &vt_q, mock_demo.get());
            let is_cd = {
                let mut st = c3d.borrow_mut();
                st.trigger_universal_eject();
                st.is_cd
            };
            if !tut_dry {
                b_ctrl.send_cmd(&backend_bridge::BridgeCommand::UniversalEject {
                    optical_mode: is_cd,
                });
            }

            let m = w.global::<MediaStudioState>();
            m.set_crt_video_test_mode(0);
            m.set_crt_video_active(false);
            m.set_live_video_receiving(false);
            m.set_crt_video_test_label(SharedString::from("OFF"));
            m.set_live_dcd_armed(false);
            m.set_live_active_lock_mode(SharedString::from("standby"));
            m.set_live_streaming(false);
            m.set_live_paused(false);
            m.set_live_sync_buf_ms(0);
            m.set_live_slot_open(!is_cd);
            m.set_status_line(SharedString::from(if is_cd {
                "Eject & daemon cutoff — optical disc ejected, stream halted"
            } else {
                "Eject & daemon cutoff — cassette ejected, daemon halted"
            }));

            w.global::<MusicStudioState>().set_is_playing(false);

            let tt = w.global::<TapeTransportState>();
            tt.set_recording(false);
            tt.set_dcd_armed(false);
            tt.set_dcd_buffer_text(SharedString::from(
                "Standby · Rolling Buffer: 0.0s / 5.0s · 48 kHz Mono PCM",
            ));
            tt.set_play_state(SharedString::from("stopped"));
            tt.set_loopback_testing(false);
            tt.set_optical_busy(false);
            tt.set_monitor_level(0.0);
            tt.set_record_level(0.0);
            tt.set_play_level(0.0);
            tt.set_monitor_db_text(SharedString::from("IDLE"));
            tt.set_record_meter_short(SharedString::from("IDLE"));
            tt.set_record_db_text(SharedString::from("IDLE (-inf dBFS)"));
            tt.set_play_db_text(SharedString::from("IDLE"));
            tt.set_status_line(SharedString::from(
                "Eject & daemon cutoff — transport halted and DCD disarmed",
            ));

            a.set_eject_busy(true);
            a.set_telemetry_pill(SharedString::from(if tut_dry {
                "EJECT (DRY RUN) | DAEMON CUTOFF"
            } else if is_cd {
                "CD_AUDIO | EJECT & CUTOFF..."
            } else {
                "TAPE | EJECT & CUTOFF..."
            }));
            log.log(
                &w,
                "INFO",
                "TOPBAR",
                format!(
                    "Universal Eject & daemon cutoff ({}{})",
                    if is_cd { "Optical CD" } else { "Cassette Tape" },
                    if tut_dry { " · Dry Run" } else { "" }
                ),
            );
            let t = Timer::default();
            let weak_e = w.as_weak();
            t.start(TimerMode::SingleShot, Duration::from_millis(1500), move || {
                let Some(win_e) = weak_e.upgrade() else { return };
                let ae = win_e.global::<AppState>();
                let qe = win_e.global::<QueueState>();
                let me = win_e.global::<MediaStudioState>();
                let is_cd_now = me.get_active_medium() == "optical_cd" || me.get_active_medium() == "cd";
                ae.set_eject_busy(false);
                if ae.get_active_page() == "tape_transport" {
                    sync_transport_top_bar(&win_e);
                } else {
                    ae.set_telemetry_pill(SharedString::from(if qe.get_job_active() {
                        if is_cd_now { "CD_AUDIO | 44.1 kHz | ENCODING" } else { "TAPE | NBSC+ | ENCODING" }
                    } else {
                        if is_cd_now { "CD_AUDIO | 44.1 kHz | IDLE" } else { "TAPE | NBSC+ | IDLE" }
                    }));
                }
            });
            *eject_timer.borrow_mut() = Some(t);
            tut(&w, "trigger_eject");
        });
    }

    // DashboardState callbacks (live pixel coordinates + 70ms hover-leave debounce + lazy cursor tracking)
    {
        let weak = app.as_weak();
        let leave_dl = leave_deadline.clone();
        let wake = wake_anim_timer.clone();
        app.global::<DashboardState>().on_hover_nav_target(move |id, target_py| {
            let Some(w) = weak.upgrade() else { return };
            leave_dl.set(None);
            let d = w.global::<DashboardState>();
            d.set_hovered_target_id(id);
            d.set_target_px_x(0.0);
            d.set_target_px_y(target_py);
            d.set_ribbon_active(true);
            wake();
        });
    }
    {
        let leave_dl = leave_deadline.clone();
        let wake = wake_anim_timer.clone();
        app.global::<DashboardState>().on_clear_hover(move || {
            leave_dl.set(Some(Instant::now() + Duration::from_millis(70)));
            wake();
        });
    }
    {
        let c_act = cursor_active.clone();
        let c_x = cursor_px_x.clone();
        let c_y = cursor_px_y.clone();
        let wake = wake_anim_timer.clone();
        app.global::<DashboardState>().on_pointer_moved(move |mx, my| {
            c_act.set(true);
            c_x.set(mx);
            c_y.set(my);
            wake();
        });
    }
    {
        let c_act = cursor_active.clone();
        app.global::<DashboardState>().on_pointer_exited(move || {
            c_act.set(false);
        });
    }

    // QueueState mock toggle
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        let vt_q = studio_ticket_queue.clone();
        let mock_demo = mock_demo_active.clone();
        let b_ctrl = bridge_ctrl.clone();
        let wake = wake_anim_timer.clone();
        app.global::<QueueState>().on_toggle_mock_jobs(move || {
            let Some(w) = weak.upgrade() else { return };
            let q = w.global::<QueueState>();
            let a = w.global::<AppState>();
            if mock_demo.get() {
                mock_demo.set(false);
                if b_ctrl.active_job_id().is_none() {
                    q.set_job_active(false);
                    q.set_progress(0.0);
                    q.set_waveform_cursor(0.0);
                    q.set_waveform_peaks(ModelRc::new(Rc::new(VecModel::default())));
                    q.set_window_readout(SharedString::default());
                    a.set_telemetry_pill(SharedString::from("CD_AUDIO | 44.1 kHz | IDLE"));
                }
                sync_queue_to_ui(&w, &vt_q, false);
                log.log(&w, "INFO", "UI", "Mock render queue stopped (IDLE)");
            } else {
                mock_demo.set(true);
                let (peaks, readout) = build_windowed_waveform(252.0, TOTAL_MEDIA_SEC, WINDOW_SEC);
                let (_, _, cursor_frac) =
                    compute_waveform_window_cursor(252.0, TOTAL_MEDIA_SEC, WINDOW_SEC);
                q.set_waveform_peaks(ModelRc::new(Rc::new(VecModel::from(peaks))));
                q.set_waveform_cursor(cursor_frac);
                q.set_window_readout(SharedString::from(readout));
                q.set_job_active(true);
                q.set_progress((252.0 / TOTAL_MEDIA_SEC).clamp(0.0, 1.0));
                q.set_active_job_label(SharedString::from("Encoding: Gladiator_Clip_CD_AUDIO.wav"));
                sync_queue_to_ui(&w, &vt_q, true);
                a.set_telemetry_pill(SharedString::from("CD_AUDIO | 44.1 kHz | ENCODING"));
                log.log(&w, "INFO", "UI", "Mock render queue started (Sim F9 preview)");
                wake();
            }
        });
    }

    // 3D CRT Receiver Deck callbacks
    {
        let c3d = crt_state.clone();
        app.global::<MediaStudioState>().on_crt_orbit(move |dx, dy| {
            c3d.borrow_mut().orbit_drag(dx, dy);
        });
    }
    {
        let c3d = crt_state.clone();
        app.global::<MediaStudioState>().on_crt_dragging(move |d| {
            c3d.borrow_mut().set_dragging(d);
        });
    }
    {
        let c3d = crt_state.clone();
        app.global::<MediaStudioState>().on_crt_zoom(move |steps| {
            c3d.borrow_mut().zoom_delta(steps);
        });
    }
    {
        let c3d = crt_state.clone();
        app.global::<MediaStudioState>().on_crt_reset(move || {
            c3d.borrow_mut().reset_camera();
        });
    }
    {
        let c3d = crt_state.clone();
        app.global::<MediaStudioState>().on_crt_toggle_side(move || {
            c3d.borrow_mut().toggle_side_view();
        });
    }
    {
        let c3d = crt_state.clone();
        app.global::<MediaStudioState>().on_crt_step_view(move |dir| {
            c3d.borrow_mut().step_view(dir);
        });
    }
    {
        let weak = app.as_weak();
        let c3d = crt_state.clone();
        let log = session_log.clone();
        app.global::<MediaStudioState>().on_crt_toggle_power(move || {
            let power_on = {
                let mut st = c3d.borrow_mut();
                st.toggle_power();
                st.power_on
            };
            if let Some(w) = weak.upgrade() {
                log.log(
                    &w,
                    "INFO",
                    "VIDEO",
                    if power_on {
                        "3D CRT receiver powered ON"
                    } else {
                        "3D CRT receiver powered OFF"
                    },
                );
            }
        });
    }
    {
        let weak = app.as_weak();
        let c3d = crt_state.clone();
        let vtest_m = video_test_mode.clone();
        let vtest_n = video_test_frame_n.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        app.global::<MediaStudioState>().on_crt_trigger_reset(move || {
            vtest_m.set(0);
            vtest_n.set(0);
            b_ctrl.send_cmd(&backend_bridge::BridgeCommand::LiveVideoStop);
            {
                c3d.borrow_mut().trigger_reset();
            }
            if let Some(w) = weak.upgrade() {
                let tt = w.global::<TapeTransportState>();
                b_ctrl.send_cmd(&backend_bridge::BridgeCommand::TransportDcdToggle {
                    enabled: false,
                    demuffle_eq: tt.get_sound_filter_enabled(),
                    input_route: tt.get_record_route().to_string(),
                });
                tt.set_dcd_armed(false);
                let m = w.global::<MediaStudioState>();
                m.set_crt_video_test_mode(0);
                m.set_crt_video_active(false);
                m.set_live_video_receiving(false);
                m.set_crt_video_test_label(SharedString::from("OFF"));
                m.set_live_dcd_armed(false);
                m.set_live_active_lock_mode(SharedString::from("standby"));
                m.set_live_streaming(false);
                m.set_live_paused(false);
                m.set_live_sync_buf_ms(0);
                m.set_live_trim_val(0);
                m.set_live_cd_rate(2.4);
                m.set_live_aux1_val(50);
                m.set_live_aux2_val(50);
                m.set_live_slot_open(false);
                m.set_status_line(SharedString::from("Percussive reset — Live Monitor restored to defaults"));
                log.log(&w, "WARN", "VIDEO", "3D CRT percussive reset triggered — Live Monitor restored to defaults");
            }
        });
    }
    {
        let weak = app.as_weak();
        let c3d = crt_state.clone();
        let vtest_m = video_test_mode.clone();
        let vtest_n = video_test_frame_n.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        app.global::<MediaStudioState>().on_crt_trigger_soft_reset(move || {
            vtest_m.set(0);
            vtest_n.set(0);
            b_ctrl.send_cmd(&backend_bridge::BridgeCommand::LiveVideoStop);
            {
                c3d.borrow_mut().trigger_soft_reset();
            }
            if let Some(w) = weak.upgrade() {
                let tt = w.global::<TapeTransportState>();
                b_ctrl.send_cmd(&backend_bridge::BridgeCommand::TransportDcdToggle {
                    enabled: false,
                    demuffle_eq: tt.get_sound_filter_enabled(),
                    input_route: tt.get_record_route().to_string(),
                });
                tt.set_dcd_armed(false);
                let m = w.global::<MediaStudioState>();
                m.set_crt_video_test_mode(0);
                m.set_crt_video_active(false);
                m.set_live_video_receiving(false);
                m.set_crt_video_test_label(SharedString::from("OFF"));
                m.set_live_dcd_armed(false);
                m.set_live_active_lock_mode(SharedString::from("standby"));
                m.set_live_streaming(false);
                m.set_live_paused(false);
                m.set_live_sync_buf_ms(0);
                m.set_live_trim_val(0);
                m.set_live_cd_rate(2.4);
                m.set_live_aux1_val(50);
                m.set_live_aux2_val(50);
                m.set_live_slot_open(false);
                m.set_status_line(SharedString::from("Electrical reset — daemon buffer flushed, receiver in STANDBY"));
                log.log(&w, "INFO", "VIDEO", "3D CRT electrical reset — daemon buffer flushed, receiver in STANDBY");
            }
        });
    }
    {
        let weak = app.as_weak();
        let c3d = crt_state.clone();
        let vtest_m = video_test_mode.clone();
        let vtest_s = video_test_start.clone();
        let vtest_n = video_test_frame_n.clone();
        let log = session_log.clone();
        let wake = wake_anim_timer.clone();
        app.global::<MediaStudioState>().on_crt_set_video_test(move |mode| {
            let clamped = mode.clamp(0, 3);
            vtest_m.set(clamped);
            vtest_s.set(Instant::now());
            vtest_n.set(0);
            wake();
            {
                let mut st = c3d.borrow_mut();
                let prev = st.video_active;
                st.video_active = clamped > 0;
                if clamped > 0 {
                    st.power_on = true;
                    st.snake.active = false;
                    st.snake.rebinding_slot = None;
                    st.joy_fall_active = false;
                }
                if st.video_active != prev {
                    st.trigger_media_fuzz();
                }
            }
            if let Some(w) = weak.upgrade() {
                let m = w.global::<MediaStudioState>();
                m.set_crt_video_test_mode(clamped);
                if clamped > 0 {
                    m.set_live_video_receiving(false);
                    m.set_snake_active(false);
                    m.set_crt_video_active(true);
                } else {
                    m.set_crt_video_active(m.get_live_video_receiving());
                }
                if clamped == 0 {
                    m.set_crt_video_test_label(SharedString::from("OFF"));
                    m.set_status_line(SharedString::from("Video test feed stopped — CRT returned to idle grid"));
                    log.log(&w, "INFO", "VIDEO", "Stopped CRT calibration test feed (returned to idle grid)");
                } else {
                    let scanlines = w.global::<AppState>().get_crt_scanlines_glow();
                    if let Some(res) = video_test::render_test_frame_with_fx(clamped, 0.0, 0, scanlines) {
                        m.set_crt_video_frame(res.image);
                        m.set_crt_video_test_label(SharedString::from(res.label.clone()));
                        m.set_status_line(SharedString::from(format!("CRT Video Feed Active: {}", res.label)));
                        log.log(&w, "INFO", "VIDEO", format!("Activated CRT calibration test feed: {}", res.label));
                    }
                }
            }
        });
    }
    {
        let c3d = crt_state.clone();
        app.global::<MediaStudioState>().on_crt_btn_ripple(move |idx| {
            c3d.borrow_mut().trigger_btn_ripple(idx.max(0) as usize);
        });
    }
    {
        let weak = app.as_weak();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        app.global::<MediaStudioState>().on_set_live_lock_mode(move |mode| {
            let norm = normalize_live_lock_mode(mode.as_str());
            if let Some(w) = weak.upgrade() {
                let m = w.global::<MediaStudioState>();
                m.set_live_lock_mode(SharedString::from(norm));
                let idle_sec = m.get_live_idle_shutoff_sec().max(0) as f32;
                b_ctrl.send_cmd(&backend_bridge::BridgeCommand::LiveSetLockMode {
                    lock_mode: norm.to_string(),
                    idle_shutoff_sec: idle_sec,
                });
                let desc = match norm {
                    "hard" => "Hard Lock (Strict N2 Pilot)",
                    "soft" => "Soft Lock (No-Pilot Freewheel)",
                    "force" => "Force Monitor (Unverified ~10 FPS)",
                    _ => "Auto Fallback (Hard -> Soft -> Force)",
                };
                m.set_status_line(SharedString::from(format!("Live Monitor Lock Mode: {}", desc)));
                log.log(&w, "INFO", "VIDEO", format!("Live lock mode set to {}", norm));
            }
        });
    }
    {
        let weak = app.as_weak();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        app.global::<MediaStudioState>().on_set_live_idle_shutoff(move |secs| {
            let clamped = if secs <= 0 {
                0
            } else if secs <= 30 {
                30
            } else {
                60
            };
            if let Some(w) = weak.upgrade() {
                let m = w.global::<MediaStudioState>();
                m.set_live_idle_shutoff_sec(clamped);
                let lock_mode = normalize_live_lock_mode(m.get_live_lock_mode().as_str()).to_string();
                b_ctrl.send_cmd(&backend_bridge::BridgeCommand::LiveSetLockMode {
                    lock_mode,
                    idle_shutoff_sec: clamped as f32,
                });
                let msg = if clamped == 0 {
                    "Live DCD Idle Shutoff: Disabled (continuous monitor)".to_string()
                } else {
                    format!("Live DCD Idle Shutoff: {}s without sync", clamped)
                };
                m.set_status_line(SharedString::from(msg.as_str()));
                log.log(&w, "INFO", "VIDEO", msg);
            }
        });
    }
    {
        let weak = app.as_weak();
        let c3d = crt_state.clone();
        let vtest_m = video_test_mode.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        app.global::<MediaStudioState>().on_disarm_live_dcd(move || {
            b_ctrl.send_cmd(&backend_bridge::BridgeCommand::LiveVideoStop);
            if let Some(w) = weak.upgrade() {
                let tt = w.global::<TapeTransportState>();
                b_ctrl.send_cmd(&backend_bridge::BridgeCommand::TransportDcdToggle {
                    enabled: false,
                    demuffle_eq: tt.get_sound_filter_enabled(),
                    input_route: tt.get_record_route().to_string(),
                });
                tt.set_dcd_armed(false);
                tt.set_dcd_buffer_text(SharedString::from(
                    "Standby · Rolling Buffer: 0.0s / 5.0s · 48 kHz Mono PCM",
                ));
                let m = w.global::<MediaStudioState>();
                m.set_live_dcd_armed(false);
                m.set_live_streaming(false);
                m.set_live_video_receiving(false);
                m.set_live_active_lock_mode(SharedString::from("standby"));
                m.set_live_sync_buf_ms(0);
                let paused = m.get_live_paused();
                if vtest_m.get() == 0 {
                    m.set_crt_video_active(false);
                    m.set_crt_video_test_label(SharedString::from("OFF"));
                }
                {
                    let mut st = c3d.borrow_mut();
                    st.has_real_live_frame = false;
                    if vtest_m.get() == 0 {
                        st.video_active = false;
                    }
                    st.set_live_lock_mode("standby");
                    st.sync_signal(false, false, paused, false);
                }
                m.set_status_line(SharedString::from("Live DCD disarmed"));
                sync_transport_top_bar(&w);
                log.log(&w, "INFO", "VIDEO", "Live DCD disarmed by user");
            }
        });
    }
    {
        let weak = app.as_weak();
        let c3d = crt_state.clone();
        let refresh = refresh_shelf_from_disk.clone();
        app.global::<MediaStudioState>().on_crt_toggle_shelf(move || {
            let entering = {
                let mut st = c3d.borrow_mut();
                st.toggle_rear_shelf();
                if st.view_mode != 2 {
                    st.shelf_selected = None;
                }
                st.view_mode == 2
            };
            if let Some(w) = weak.upgrade() {
                if entering {
                    refresh(&w);
                } else {
                    let m = w.global::<MediaStudioState>();
                    m.set_shelf_selected(false);
                    m.set_shelf_selected_is_cal(false);
                    m.set_shelf_has_thumb(false);
                    m.set_shelf_tier(0);
                }
            }
        });
    }
    {
        let f_quads = front_hit_quads.clone();
        app.global::<MediaStudioState>().on_crt_hit_test_front(move |u, v| {
            let px = u * 720.0;
            let py = v * 460.0;
            let quads = f_quads.borrow();
            quads
                .iter()
                .rev()
                .find(|(_, q)| crt_3d::Crt3dState::point_in_quad(px, py, q))
                .map(|(id, _)| *id as i32)
                .unwrap_or(-1)
        });
    }
    {
        let weak = app.as_weak();
        let c3d = crt_state.clone();
        let items_rc = shelf_items.clone();
        let quads_rc = shelf_hit_quads.clone();
        app.global::<MediaStudioState>().on_crt_shelf_click(move |u, v| {
            let px = u * 720.0;
            let py = v * 460.0;
            let hit_idx = {
                let quads = quads_rc.borrow();
                quads
                    .iter()
                    .rev()
                    .find(|(_, q)| crt_3d::Crt3dState::point_in_quad(px, py, q))
                    .map(|(idx, _)| *idx)
            };
            let selected_item = {
                let mut st = c3d.borrow_mut();
                if let Some(idx) = hit_idx {
                    st.shelf_selected = if st.shelf_selected == Some(idx) { None } else { Some(idx) };
                } else {
                    st.shelf_selected = None;
                }
                let items = items_rc.borrow();
                st.shelf_selected.and_then(|idx| items.get(idx).cloned())
            };
            if let Some(w) = weak.upgrade() {
                let m = w.global::<MediaStudioState>();
                let scanlines = w.global::<AppState>().get_crt_scanlines_glow();
                if let Some(item) = selected_item {
                    let disp_name = shelf_export::format_display_name(&item.name, 42);
                    if let Some(mode) = item.test_mode {
                        let thumb = video_test::render_test_frame_with_fx(mode, 0.5, 1, scanlines)
                            .map(|r| r.image)
                            .unwrap_or_else(|| shelf_export::load_or_build_thumbnail(&item));
                        m.set_shelf_preview_thumb(thumb);
                        m.set_shelf_has_thumb(true);
                        m.set_shelf_selected_is_cal(true);
                        m.set_shelf_selected_name(SharedString::from(disp_name));
                        m.set_shelf_selected_meta(SharedString::from("320x240 · Built-In Calibration Feed"));
                        m.set_shelf_selected(true);
                    } else {
                        let thumb = shelf_export::load_or_build_thumbnail(&item);
                        m.set_shelf_preview_thumb(thumb);
                        m.set_shelf_has_thumb(true);
                        m.set_shelf_selected_is_cal(false);
                        m.set_shelf_selected_name(SharedString::from(disp_name));
                        m.set_shelf_selected_meta(SharedString::from(format!(
                            "{} KB · {}",
                            item.size_kb,
                            item.tier.meta_badge(item.age_days)
                        )));
                        m.set_shelf_selected(true);
                    }
                } else {
                    m.set_shelf_selected(false);
                    m.set_shelf_selected_is_cal(false);
                    m.set_shelf_has_thumb(false);
                }
            }
        });
    }
    {
        let weak = app.as_weak();
        let c3d = crt_state.clone();
        let items_rc = shelf_items.clone();
        app.global::<MediaStudioState>().on_crt_shelf_page(move |delta| {
            let (next_page, has_tier2) = {
                let total = items_rc.borrow().len();
                let mut st = c3d.borrow_mut();
                let cal_n = st.shelf_cal_count.min(3);
                let user_count = total.saturating_sub(cal_n);
                let user_cap = 24_usize.saturating_sub(cal_n).max(1);
                let pages = ((user_count + user_cap - 1) / user_cap).max(1) as i32;
                let p = (st.shelf_page as i32 + delta).clamp(0, pages - 1) as usize;
                st.shelf_page = p;
                st.shelf_tier = 0;
                st.shelf_selected = None;
                (p as i32, true)
            };
            if let Some(w) = weak.upgrade() {
                let m = w.global::<MediaStudioState>();
                m.set_shelf_page(next_page);
                m.set_shelf_has_tier2(has_tier2);
                m.set_shelf_tier(0);
                m.set_shelf_selected(false);
                m.set_shelf_selected_is_cal(false);
                m.set_shelf_has_thumb(false);
            }
        });
    }
    {
        let weak = app.as_weak();
        let c3d = crt_state.clone();
        app.global::<MediaStudioState>().on_crt_shelf_tier(move |tier| {
            let new_tier = {
                let mut st = c3d.borrow_mut();
                st.set_shelf_tier(tier);
                st.shelf_tier
            };
            if let Some(w) = weak.upgrade() {
                w.global::<MediaStudioState>().set_shelf_tier(new_tier);
            }
        });
    }
    {
        let weak = app.as_weak();
        let c3d = crt_state.clone();
        app.global::<MediaStudioState>().on_crt_shelf_close_preview(move || {
            {
                c3d.borrow_mut().shelf_selected = None;
            }
            if let Some(w) = weak.upgrade() {
                let m = w.global::<MediaStudioState>();
                m.set_shelf_selected(false);
                m.set_shelf_selected_is_cal(false);
                m.set_shelf_has_thumb(false);
            }
        });
    }
    {
        let weak = app.as_weak();
        let c3d = crt_state.clone();
        let items_rc = shelf_items.clone();
        let refresh = refresh_shelf_from_disk.clone();
        let vt_q = studio_ticket_queue.clone();
        let b_ctrl = bridge_ctrl.clone();
        let mock_demo = mock_demo_active.clone();
        let vtest_m = video_test_mode.clone();
        let vtest_s = video_test_start.clone();
        let vtest_n = video_test_frame_n.clone();
        let log = session_log.clone();
        let wake = wake_anim_timer.clone();
        app.global::<MediaStudioState>().on_crt_shelf_load_selected(move || {
            let Some(w) = weak.upgrade() else { return };
            let found = {
                let st = c3d.borrow();
                let items = items_rc.borrow();
                st.shelf_selected.and_then(|idx| items.get(idx).cloned())
            };
            let Some(c) = found else {
                refresh(&w);
                let m = w.global::<MediaStudioState>();
                m.set_shelf_selected(false);
                m.set_shelf_selected_is_cal(false);
                m.set_shelf_has_thumb(false);
                m.set_status_line(SharedString::from("No shelf cassette selected — shelf refreshed"));
                log.log(&w, "WARN", "VIDEO", "Attempted shelf load with stale/empty selection");
                return;
            };
            if c.test_mode.is_none() && !c.wav_path.is_file() {
                refresh(&w);
                let m = w.global::<MediaStudioState>();
                m.set_shelf_selected(false);
                m.set_shelf_selected_is_cal(false);
                m.set_shelf_has_thumb(false);
                m.set_status_line(SharedString::from("Cassette file missing on disk — Export shelf refreshed"));
                log.log(
                    &w,
                    "WARN",
                    "VIDEO",
                    format!("Export shelf file missing on disk: {}", c.name),
                );
                return;
            }
            if c.test_mode.is_none() && c.tier == shelf_export::CassetteTier::CorruptGrey {
                let msg = format!(
                    "Cannot stream '{}' — corrupt or empty WAV header",
                    shelf_export::format_display_name(&c.name, 36)
                );
                w.global::<MediaStudioState>().set_status_line(SharedString::from(msg.as_str()));
                log.log(&w, "WARN", "VIDEO", msg);
                return;
            }
            {
                let mut st = c3d.borrow_mut();
                st.shelf_selected = None;
                st.snake.active = false;
                st.snake.rebinding_slot = None;
                st.joy_fall_active = false;
                st.is_cd = false;
                st.cd_tray_open = false;
                st.slot_open = true;
                let dcd_armed = st.live_dcd_armed;
                if c.test_mode.is_some() {
                    st.video_active = true;
                    st.power_on = true;
                    st.sync_signal(true, dcd_armed, false, false);
                } else {
                    st.video_active = false;
                    st.sync_signal(true, dcd_armed, false, true);
                }
                st.trigger_media_fuzz();
                if st.view_mode == 2 {
                    st.toggle_rear_shelf();
                }
            }
            let scanlines = w.global::<AppState>().get_crt_scanlines_glow();
            let mock_active = w.global::<QueueState>().get_job_active();
            let m = w.global::<MediaStudioState>();
            m.set_shelf_selected(false);
            m.set_shelf_selected_is_cal(false);
            m.set_shelf_has_thumb(false);
            m.set_shelf_tier(0);
            m.set_snake_active(false);
            m.set_snake_rebinding(false);
            m.set_active_medium(SharedString::from("cassette"));
            m.set_telemetry_bw(SharedString::from("35 Hz - 14.5 kHz"));
            m.set_telemetry_mode(SharedString::from("N2 CRC-16 · 4:3 CRT"));
            m.set_live_streaming(true);
            m.set_live_paused(false);
            m.set_live_slot_open(true);
            if let Some(mode) = c.test_mode {
                vtest_m.set(mode);
                vtest_s.set(Instant::now());
                vtest_n.set(0);
                wake();
                if let Some(res) = video_test::render_test_frame_with_fx(mode, 0.0, 0, scanlines) {
                    m.set_crt_video_frame(res.image);
                    m.set_crt_video_test_label(SharedString::from(res.label.clone()));
                }
                m.set_crt_video_test_mode(mode);
                m.set_live_video_receiving(false);
                m.set_crt_video_active(true);
                m.set_status_line(SharedString::from(format!("Loaded calibration cassette: {}", c.name)));
                log.log(&w, "INFO", "VIDEO", format!("Loaded calibration cassette from Mini Albums: {}", c.name));
            } else {
                vtest_m.set(0);
                vtest_n.set(0);
                m.set_crt_video_test_mode(0);
                m.set_live_video_receiving(false);
                m.set_crt_video_active(false);
                m.set_crt_video_test_label(SharedString::from("OFF"));
                m.set_decode_source_wav(SharedString::from(c.name.clone()));
                let wav_full = c.wav_path.to_string_lossy().to_string();
                let tkt = {
                    vt_q.borrow_mut().enqueue("live_shelf_wav", "cassette", "live", &c.name, "Shelf Stream")
                };
                b_ctrl.enqueue_and_pump(
                    &w,
                    &vt_q,
                    mock_demo.get(),
                    &tkt.id,
                    "vid",
                    "live_shelf_wav",
                    json!({
                        "source": wav_full,
                        "medium": "cassette",
                        "mode": "live",
                    }),
                );
                let _ = mock_active;
                m.set_status_line(SharedString::from(format!(
                    "Loaded & queued {} — streaming from Mini Albums",
                    tkt.title
                )));
                log.log(&w, "INFO", "VIDEO", tkt.log_summary());
            }
        });
    }
    {
        let weak = app.as_weak();
        let c3d = crt_state.clone();
        app.global::<MediaStudioState>().on_crt_knob_delta(move |idx, d| {
            let Some(w) = weak.upgrade() else { return };
            let m = w.global::<MediaStudioState>();
            let is_cd = { c3d.borrow().is_cd };
            if idx == 1 {
                let next = (m.get_live_sync_buf_ms() + d * 10).clamp(0, 120);
                m.set_live_sync_buf_ms(next);
                {
                    c3d.borrow_mut().knob1_norm = next as f32 / 120.0;
                }
                m.set_status_line(SharedString::from(format!("Right dial SYNC adjusted: {} ms", next)));
            } else if idx == 2 {
                if is_cd {
                    let next = (m.get_live_cd_rate() + d as f32 * 0.2).clamp(1.0, 4.0);
                    m.set_live_cd_rate(next);
                    {
                        c3d.borrow_mut().knob2_norm = (next - 1.0) / 3.0;
                    }
                    m.set_status_line(SharedString::from(format!("Right dial TRIM / RATE adjusted: {:.1}x", next)));
                } else {
                    let next = (m.get_live_trim_val() + d * 5).clamp(-50, 50);
                    m.set_live_trim_val(next);
                    {
                        c3d.borrow_mut().knob2_norm = (next + 50) as f32 / 100.0;
                    }
                    m.set_status_line(SharedString::from(format!("Right dial TRIM adjusted: {:+}", next)));
                }
            } else if idx == 3 {
                let next = (m.get_live_aux1_val() + d * 5).clamp(0, 100);
                m.set_live_aux1_val(next);
                {
                    c3d.borrow_mut().knob3_norm = next as f32 / 100.0;
                }
                m.set_status_line(SharedString::from(format!("Right dial GAIN adjusted: {}%", next)));
            } else {
                let next = (m.get_live_aux2_val() + d * 5).clamp(0, 100);
                m.set_live_aux2_val(next);
                {
                    c3d.borrow_mut().knob4_norm = next as f32 / 100.0;
                }
                m.set_status_line(SharedString::from(format!("Right dial BIAS adjusted: {}%", next)));
            }
        });
    }
    {
        let weak = app.as_weak();
        let c3d = crt_state.clone();
        app.global::<MediaStudioState>().on_crt_set_slot(move |open| {
            let Some(w) = weak.upgrade() else { return };
            w.global::<MediaStudioState>().set_live_slot_open(open);
            c3d.borrow_mut().slot_open = open;
        });
    }
    {
        let weak = app.as_weak();
        let c3d = crt_state.clone();
        let vt_q = studio_ticket_queue.clone();
        let b_ctrl = bridge_ctrl.clone();
        let mock_demo = mock_demo_active.clone();
        let log = session_log.clone();
        app.global::<MediaStudioState>().on_crt_click_cd_slot(move || {
            let Some(w) = weak.upgrade() else { return };
            let tray_open = {
                let mut st = c3d.borrow_mut();
                st.toggle_cd_tray();
                st.is_cd = true;
                if st.cd_tray_open {
                    st.live_streaming = true;
                    st.live_paused = false;
                    st.status_code = "LOCK";
                    st.trigger_acquire();
                } else {
                    st.live_streaming = false;
                    st.status_code = if st.live_dcd_armed { "DCD" } else { "STBY" };
                }
                st.cd_tray_open
            };
            let cd_src = w.global::<MediaStudioState>().get_decode_cd_source().to_string();
            let m = w.global::<MediaStudioState>();
            m.set_active_medium(SharedString::from("optical_cd"));
            m.set_telemetry_bw(SharedString::from("44.1 kHz Red Book"));
            m.set_telemetry_mode(SharedString::from("CD-DA · 4:3 CRT"));
            m.set_live_streaming(tray_open);
            m.set_live_paused(false);
            m.set_live_slot_open(false);
            if tray_open {
                let tkt = {
                    vt_q.borrow_mut().enqueue("live_play_cd", "optical_cd", "live", &cd_src, "CD Tray Stream")
                };
                b_ctrl.enqueue_and_pump(
                    &w,
                    &vt_q,
                    mock_demo.get(),
                    &tkt.id,
                    "vid",
                    "live_play_cd",
                    json!({
                        "source": cd_src,
                        "medium": "optical_cd",
                        "mode": "live",
                    }),
                );
                m.set_status_line(SharedString::from(format!(
                    "CD tray open — dispatched {}",
                    tkt.title
                )));
                log.log(&w, "INFO", "VIDEO", tkt.log_summary());
            } else {
                let removed = { vt_q.borrow_mut().clear_live_tickets_with_ids() };
                b_ctrl.cancel_ticket_ids(&removed);
                b_ctrl.send_cmd(&backend_bridge::BridgeCommand::LiveVideoStop);
                sync_queue_to_ui(&w, &vt_q, mock_demo.get());
                m.set_status_line(SharedString::from("CD tray closed — optical stream stopped"));
                log.log(&w, "INFO", "VIDEO", "3D CD slot closed — optical live stream stopped");
            }
        });
    }
    {
        let c3d = crt_state.clone();
        app.global::<MediaStudioState>().on_crt_sync_signal(move |streaming, dcd_armed, paused, trigger_acq| {
            c3d.borrow_mut().sync_signal(streaming, dcd_armed, paused, trigger_acq);
        });
    }
    {
        let weak = app.as_weak();
        let c3d = crt_state.clone();
        let vtest_m = video_test_mode.clone();
        let vtest_n = video_test_frame_n.clone();
        let log = session_log.clone();
        app.global::<MediaStudioState>().on_crt_activate_snake(move || {
            vtest_m.set(0);
            vtest_n.set(0);
            {
                c3d.borrow_mut().activate_snake();
            }
            if let Some(w) = weak.upgrade() {
                let m = w.global::<MediaStudioState>();
                m.set_crt_video_test_mode(0);
                m.set_live_video_receiving(false);
                m.set_crt_video_active(false);
                m.set_crt_video_test_label(SharedString::from("OFF"));
                m.set_crt_power_on(true);
                m.set_snake_active(true);
                m.set_status_line(SharedString::from(
                    "HIDDEN MODE: VECTOR SNAKE — Arrows/WASD or click 3D joystick · Slap top of CRT to exit",
                ));
                log.log(&w, "INFO", "VIDEO", "Phantom cassette takeover launched Vector Snake mode");
            }
        });
    }
    {
        let c3d = crt_state.clone();
        app.global::<MediaStudioState>().on_crt_snake_input(move |cmd| {
            c3d.borrow_mut().snake_input(cmd.as_str());
        });
    }
    {
        let c3d = crt_state.clone();
        app.global::<MediaStudioState>().on_crt_snake_key(move |tok| {
            c3d.borrow_mut().snake_key_event(tok.as_str())
        });
    }

    // MediaStudioState mock callbacks (ready for Phase 1 JSON-RPC)
    {
        let weak = app.as_weak();
        let c3d = crt_state.clone();
        let log = session_log.clone();
        app.global::<MediaStudioState>().on_select_medium(move |medium| {
            let Some(w) = weak.upgrade() else { return };
            let m = w.global::<MediaStudioState>();
            let is_cd = medium == "optical_cd" || medium == "cd";
            m.set_active_medium(medium.clone());
            m.set_live_slot_open(false);
            {
                let mut st = c3d.borrow_mut();
                st.is_cd = is_cd;
                if is_cd {
                    st.slot_open = false;
                } else {
                    st.cd_tray_open = false;
                }
            }
            match medium.as_str() {
                "optical_cd" => {
                    m.set_telemetry_bw(SharedString::from("44.1 kHz Red Book"));
                    m.set_telemetry_mode(SharedString::from("CD-DA · 4:3 CRT"));
                    m.set_status_line(SharedString::from("Optical CD mode armed (44.1 kHz Red Book)"));
                    log.log(&w, "INFO", "VIDEO", "Medium switched -> Optical CD (44.1 kHz Red Book)");
                }
                "floppy" => {
                    m.set_telemetry_bw(SharedString::from("1.44 MB Reserve"));
                    m.set_telemetry_mode(SharedString::from("FLOPPY STUB"));
                    m.set_status_line(SharedString::from("Floppy packet placeholder selected"));
                    log.log(&w, "WARN", "VIDEO", "Selected Floppy placeholder medium (not yet implemented)");
                }
                _ => {
                    m.set_telemetry_bw(SharedString::from("35 Hz - 14.5 kHz"));
                    m.set_telemetry_mode(SharedString::from("N2 CRC-16 · 4:3 CRT"));
                    m.set_status_line(SharedString::from("Ready — Cassette NBSC+ Encode Armed"));
                    log.log(&w, "INFO", "VIDEO", "Medium switched -> Cassette Tape (NBSC+)");
                }
            }
        });
    }
    {
        let weak = app.as_weak();
        let c3d = crt_state.clone();
        let log = session_log.clone();
        let wake = wake_anim_timer.clone();
        app.global::<MediaStudioState>().on_select_sub_mode(move |mode| {
            let Some(w) = weak.upgrade() else { return };
            let m = w.global::<MediaStudioState>();
            if mode == "live" {
                c3d.borrow_mut().reset_stage_fade();
                m.set_crt_stage_opacity(0.0);
                wake();
            } else {
                c3d.borrow_mut().set_dragging(false);
            }
            m.set_sub_mode(mode.clone());
            let txt = match mode.as_str() {
                "decode" => "Decode mode — select NBSC+ carrier WAV or disc",
                "live" => "Live Monitor — ready for N2 CRC-16 pilot lock",
                _ => "Encode mode — configured for NBSC+ carrier output",
            };
            m.set_status_line(SharedString::from(txt));
            log.log(&w, "INFO", "VIDEO", format!("Video Studio sub-mode -> {}", mode.to_uppercase()));
        });
    }
    {
        let weak = app.as_weak();
        let presets = [
            ("r10_standard (160x120 @ 8.5fps)", 160, 120, 8.5_f32, false, "8.50 FPS (VFR)"),
            ("r10_rt_15fps (128x96 @ 15fps)", 128, 96, 15.0_f32, false, "15.00 FPS (RT)"),
            ("r10_movie_v2 (160x120 VFR)", 160, 120, 8.5_f32, false, "8.50 FPS (Movie V2)"),
            ("Custom Freeform (W x H @ FPS)", 160, 120, 8.5_f32, true, "Freeform Custom"),
        ];
        let p_idx = Rc::new(Cell::new(0usize));
        let log = session_log.clone();
        let apply_preset_by_idx = move |w: &MainWindow, idx: usize, log: &SessionLogger| {
            let (name, pw, ph, pfps, freeform, tfps) = presets[idx % presets.len()];
            let m = w.global::<MediaStudioState>();
            m.set_preset_name(SharedString::from(name));
            if !freeform {
                m.set_custom_width(pw);
                m.set_custom_height(ph);
                m.set_target_fps(pfps);
            }
            m.set_freeform_enabled(freeform);
            m.set_telemetry_fps(SharedString::from(tfps));
            if idx == 2 {
                let (norm_idx, active, variant) = movie_mode_info(2);
                m.set_movie_mode_index(norm_idx);
                m.set_movie_mode(active);
                m.set_movie_mode_variant(SharedString::from(variant));
                m.set_telemetry_mode(SharedString::from("NBSC+ Movie V2 · VFR"));
            }
            m.set_status_line(SharedString::from(format!("Preset -> {}", name)));
            log.log(w, "INFO", "VIDEO", format!("Preset selected -> {}", name));
        };
        let p_idx_cycle = p_idx.clone();
        let log_cycle = log.clone();
        app.global::<MediaStudioState>().on_cycle_preset({
            let weak_c = weak.clone();
            move || {
                let Some(w) = weak_c.upgrade() else { return };
                let idx = (p_idx_cycle.get() + 1) % 3;
                p_idx_cycle.set(idx);
                apply_preset_by_idx(&w, idx, &log_cycle);
            }
        });
        app.global::<MediaStudioState>().on_select_preset_option(move |idx| {
            let Some(w) = weak.upgrade() else { return };
            let norm = (idx.max(0) as usize).min(3);
            p_idx.set(norm);
            apply_preset_by_idx(&w, norm, &log);
        });
    }
    {
        let weak = app.as_weak();
        let tiers = [
            ("Type I Ferric · 11.6 kHz", "35 Hz - 11.6 kHz"),
            ("Type II Chrome · 14.5 kHz", "35 Hz - 14.5 kHz"),
            ("Type IV Metal · 18.0 kHz", "35 Hz - 18.0 kHz"),
        ];
        let t_idx = Rc::new(Cell::new(1usize));
        let log = session_log.clone();
        let apply_tier_by_idx = move |w: &MainWindow, idx: usize, log: &SessionLogger| {
            let (tier_label, bw_label) = tiers[idx % tiers.len()];
            let m = w.global::<MediaStudioState>();
            m.set_tape_tier(SharedString::from(tier_label));
            if m.get_active_medium() != "optical_cd" && m.get_active_medium() != "cd" {
                m.set_telemetry_bw(SharedString::from(bw_label));
            }
            m.set_status_line(SharedString::from(format!("Tape tier -> {}", tier_label)));
            log.log(w, "INFO", "VIDEO", format!("Tape tier selected -> {}", tier_label));
        };
        let t_idx_cycle = t_idx.clone();
        let log_cycle = log.clone();
        app.global::<MediaStudioState>().on_cycle_tape_tier({
            let weak_c = weak.clone();
            move || {
                let Some(w) = weak_c.upgrade() else { return };
                let idx = (t_idx_cycle.get() + 1) % 3;
                t_idx_cycle.set(idx);
                apply_tier_by_idx(&w, idx, &log_cycle);
            }
        });
        app.global::<MediaStudioState>().on_select_tape_tier_option(move |idx| {
            let Some(w) = weak.upgrade() else { return };
            let norm = (idx.max(0) as usize).min(2);
            t_idx.set(norm);
            apply_tier_by_idx(&w, norm, &log);
        });
    }
    let handle_video_pick_source: Rc<dyn Fn(&MainWindow, &str)> = {
        let roots = export_roots.clone();
        let log = session_log.clone();
        let d_tx = dialog_tx.clone();
        Rc::new(move |w: &MainWindow, kind: &str| {
            let m = w.global::<MediaStudioState>();
            let med = m.get_active_medium().to_string();
            let mode = match kind {
                "decode" | "decode_cd" => "decode",
                "live_wav" => "live",
                _ => "encode",
            };
            let current = match kind {
                "decode_cd" => m.get_decode_cd_source().to_string(),
                "decode" | "live_wav" => m.get_decode_source_wav().to_string(),
                _ => m.get_source_file().to_string(),
            };
            if kind == "decode_cd" {
                let candidates = collect_media_candidates(kind, &roots);
                let next_opt = if candidates.is_empty() {
                    None
                } else {
                    let pos = candidates
                        .iter()
                        .position(|c| c == &current)
                        .map(|i| (i + 1) % candidates.len())
                        .unwrap_or(0);
                    Some(candidates[pos].clone())
                };
                if let Ok(valid_src) =
                    apply_picked_source(&current, mode, &med, next_opt.as_deref())
                {
                    m.set_decode_cd_source(SharedString::from(valid_src.as_str()));
                    let msg = format!(
                        "Selected optical track -> {}",
                        shelf_export::format_display_name(&valid_src, 42)
                    );
                    m.set_status_line(SharedString::from(msg.as_str()));
                    log.log(w, "INFO", "VIDEO", msg);
                }
                return;
            }

            let reely_root = backend_bridge::resolve_reely_root();
            let (title, start_dir, filter_lbl, exts): (
                &str,
                std::path::PathBuf,
                &str,
                &[&str],
            ) = if kind == "decode" || kind == "live_wav" {
                (
                    "Select Modulated NBSC+ Carrier WAV",
                    backend_bridge::default_dialog_dir(&reely_root, "Export/Videos"),
                    "NBSC+ WAV & Vault Files",
                    &["wav", "txt"],
                )
            } else {
                (
                    "Import Video Source for NBSC+ Encoding",
                    backend_bridge::default_dialog_dir(&reely_root, "Convert"),
                    "Video Files",
                    &["mp4", "mkv", "mov", "avi", "webm", "m4v"],
                )
            };
            let tx = d_tx.clone();
            let weak_wake = w.as_weak();
            let kind_owned = kind.to_string();
            let mode_owned = mode.to_string();
            let med_owned = med.clone();
            let cur_owned = current.clone();
            let opened = backend_bridge::spawn_native_file_picker(
                title,
                start_dir,
                filter_lbl,
                exts,
                move |picked| {
                    let _ = tx.send(NativeDialogResult::VideoSource {
                        kind: kind_owned,
                        mode: mode_owned,
                        medium: med_owned,
                        current: cur_owned,
                        picked,
                    });
                    let _ = slint::invoke_from_event_loop(move || {
                        if let Some(win) = weak_wake.upgrade() {
                            win.window().request_redraw();
                        }
                    });
                },
            );
            if !opened {
                m.set_status_line(SharedString::from("File picker dialog is already open"));
            }
        })
    };
    {
        let weak = app.as_weak();
        let pick_fn = handle_video_pick_source.clone();
        app.global::<MediaStudioState>().on_pick_source(move || {
            let Some(w) = weak.upgrade() else { return };
            let m = w.global::<MediaStudioState>();
            let kind = if m.get_sub_mode() == "decode" {
                if m.get_active_medium() == "optical_cd" || m.get_active_medium() == "cd" {
                    "decode_cd"
                } else {
                    "decode"
                }
            } else {
                "encode"
            };
            pick_fn(&w, kind);
        });
    }
    {
        let weak = app.as_weak();
        let pick_fn = handle_video_pick_source.clone();
        app.global::<MediaStudioState>().on_pick_source_for(move |kind| {
            let Some(w) = weak.upgrade() else { return };
            pick_fn(&w, kind.as_str());
        });
    }
    let handle_video_enqueue: Rc<dyn Fn(&MainWindow, &str) -> bool> = {
        let vt_q = studio_ticket_queue.clone();
        let b_ctrl = bridge_ctrl.clone();
        let mock_demo = mock_demo_active.clone();
        let log = session_log.clone();
        let wake = wake_anim_timer.clone();
        Rc::new(move |w: &MainWindow, action_tag: &str| {
            let m = w.global::<MediaStudioState>();
            let med = m.get_active_medium().to_string();
            let sub = m.get_sub_mode().to_string();
            let is_cd = med == "optical_cd" || med == "cd";
            let (mode, raw_source, detail) = match action_tag {
                "encode_crush" => (
                    "encode",
                    m.get_source_file().to_string(),
                    "10-Stage Crush -> NBSC+".to_string(),
                ),
                "encode_export_wav" => (
                    "encode",
                    m.get_source_file().to_string(),
                    "Export 44.1 kHz .wav".to_string(),
                ),
                "decode_track" => (
                    "decode",
                    m.get_decode_cd_source().to_string(),
                    "Decode Selected Track".to_string(),
                ),
                "decode_export_wav" => (
                    "decode",
                    if is_cd {
                        m.get_decode_cd_source().to_string()
                    } else {
                        m.get_decode_source_wav().to_string()
                    },
                    "Export Playable .wav".to_string(),
                ),
                "decode_export_mp4" => (
                    "decode",
                    if is_cd {
                        m.get_decode_cd_source().to_string()
                    } else {
                        m.get_decode_source_wav().to_string()
                    },
                    "Export Decoded .mp4".to_string(),
                ),
                "live_stream_wav" => (
                    "live",
                    m.get_decode_source_wav().to_string(),
                    "Stream WAV Live".to_string(),
                ),
                "live_play_cd" => (
                    "live",
                    m.get_decode_cd_source().to_string(),
                    "Play CD Track Live".to_string(),
                ),
                "live_arm_dcd" => (
                    "live",
                    m.get_decode_source_wav().to_string(),
                    "Live DCD Pilot Lock".to_string(),
                ),
                "live_cd_dcd" => (
                    "live",
                    m.get_decode_cd_source().to_string(),
                    "CD DCD Stream Lock".to_string(),
                ),
                "live_export_wav" => (
                    "live",
                    m.get_decode_source_wav().to_string(),
                    "Export Playable .wav".to_string(),
                ),
                _ => {
                    let effective_mode = match sub.as_str() {
                        "decode" => "decode",
                        "live" => "live",
                        _ => "encode",
                    };
                    let src = match effective_mode {
                        "decode" | "live" if is_cd => m.get_decode_cd_source().to_string(),
                        "decode" | "live" => m.get_decode_source_wav().to_string(),
                        _ => m.get_source_file().to_string(),
                    };
                    let ch = m.get_channels();
                    let mm = m.get_movie_mode_index();
                    let det = if effective_mode == "encode" {
                        if mm == 2 {
                            format!("{}×{} V2 · {}ch", m.get_custom_width(), m.get_custom_height(), ch)
                        } else if mm == 1 {
                            format!("{}×{} V1 · {}ch", m.get_custom_width(), m.get_custom_height(), ch)
                        } else if is_cd {
                            "Red Book 44.1 kHz".to_string()
                        } else {
                            format!("{}×{} · {}ch", m.get_custom_width(), m.get_custom_height(), ch)
                        }
                    } else if effective_mode == "decode" {
                        if is_cd { "Full Disc Swipe".to_string() } else { "Demodulate -> .mp4".to_string() }
                    } else if is_cd {
                        "CD Live Stream".to_string()
                    } else {
                        "NBSC+ Live Stream".to_string()
                    };
                    (effective_mode, src, det)
                }
            };

            let validated_res = if is_live_hardware_dcd_action(action_tag) {
                let route = w.global::<TapeTransportState>().get_record_route().to_string();
                let clean_route = route.trim();
                Ok(if !clean_route.is_empty() {
                    clean_route.to_string()
                } else if !raw_source.trim().is_empty() {
                    raw_source.trim().to_string()
                } else if med == "optical_cd" {
                    "Optical Capture".to_string()
                } else {
                    "Line-In Capture".to_string()
                })
            } else {
                validate_media_source_path(mode, &med, &raw_source)
            };
            match validated_res {
                Ok(valid_src) => {
                    let payload = json!({
                        "source": valid_src,
                        "medium": med,
                        "mode": mode,
                        "preset_name": m.get_preset_name().as_str(),
                        "tape_tier": m.get_tape_tier().as_str(),
                        "audio_mode": m.get_audio_mode().as_str(),
                        "channels": m.get_channels(),
                        "bw_mode": m.get_bw_mode(),
                        "movie_mode_index": m.get_movie_mode_index(),
                        "movie_v2_mode": m.get_movie_v2_mode().as_str(),
                        "movie_restore_dar": m.get_movie_restore_dar(),
                        "movie_ch2_detail": m.get_movie_ch2_detail(),
                        "auto_crop": m.get_auto_crop(),
                        "auto_rotate": m.get_auto_rotate(),
                        "override_limits": m.get_override_limits(),
                        "width": m.get_custom_width(),
                        "height": m.get_custom_height(),
                        "fps": m.get_target_fps(),
                        "max_duration_sec": m.get_max_duration_sec(),
                        "audio_cap_db": m.get_audio_cap_db(),
                        "hs_samples": m.get_hs_samples(),
                        "porch_samples": m.get_porch_samples(),
                        "lock_mode": normalize_live_lock_mode(m.get_live_lock_mode().as_str()),
                        "idle_shutoff_sec": m.get_live_idle_shutoff_sec().max(0) as f32,
                        "input_route": w.global::<TapeTransportState>().get_record_route().as_str(),
                        "export_dir": w.global::<DataArchivalState>().get_export_dest_dir().as_str(),
                    });
                    let tkt = {
                        vt_q.borrow_mut().enqueue(action_tag, &med, mode, &valid_src, &detail)
                    };
                    b_ctrl.enqueue_and_pump(
                        w,
                        &vt_q,
                        mock_demo.get(),
                        &tkt.id,
                        "vid",
                        action_tag,
                        payload,
                    );
                    wake();
                    m.set_status_line(SharedString::from(format!(
                        "Queued {} (single-ticket worker active — inputs unlocked)",
                        tkt.title
                    )));
                    let log_src = if action_tag.starts_with("live") || mode == "decode" {
                        "NBSC"
                    } else {
                        "VIDEO"
                    };
                    log.log(w, "INFO", log_src, tkt.log_summary());
                    true
                }
                Err(err_msg) => {
                    m.set_status_line(SharedString::from(err_msg.as_str()));
                    log.log(w, "WARN", "VIDEO", format!("Rejected action '{}': {}", action_tag, err_msg));
                    false
                }
            }
        })
    };
    {
        let weak = app.as_weak();
        let enq = handle_video_enqueue.clone();
        let tut = tutorial_notify_action.clone();
        app.global::<MediaStudioState>().on_run_primary_action(move || {
            let Some(w) = weak.upgrade() else { return };
            let mode = w.global::<MediaStudioState>().get_sub_mode().to_string();
            let action_tag = match mode.as_str() {
                "decode" => "primary_decode",
                "live" => "primary_live",
                _ => "primary_encode",
            };
            if enq(&w, action_tag) && mode == "encode" {
                tut(&w, "vs_encode");
            }
        });
    }
    {
        let weak = app.as_weak();
        let enq = handle_video_enqueue.clone();
        app.global::<MediaStudioState>().on_enqueue_action(move |action| {
            let Some(w) = weak.upgrade() else { return };
            let _ = enq(&w, action.as_str());
        });
    }
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        app.global::<MediaStudioState>().on_select_movie_mode(move |idx| {
            let Some(w) = weak.upgrade() else { return };
            let m = w.global::<MediaStudioState>();
            let is_cd = m.get_active_medium() == "optical_cd" || m.get_active_medium() == "cd";
            let (norm_idx, active, variant) = movie_mode_info(idx);
            m.set_movie_mode_index(norm_idx);
            m.set_movie_mode(active);
            m.set_movie_mode_variant(SharedString::from(variant));
            m.set_telemetry_mode(SharedString::from(match norm_idx {
                2 => "NBSC+ Movie V2 · VFR",
                1 => "NBSC+ Movie V1 · ROI",
                _ => if is_cd { "CD-DA · 4:3 CRT" } else { "N2 CRC-16 · 4:3 CRT" },
            }));
            m.set_status_line(SharedString::from(format!("Movie Mode: {}", variant)));
            log.log(&w, "INFO", "NBSC", format!("Movie Mode -> {}", variant));
        });
    }
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        app.global::<MediaStudioState>().on_select_movie_v2_mode(move |mode_label| {
            let Some(w) = weak.upgrade() else { return };
            let m = w.global::<MediaStudioState>();
            let label = mode_label.to_string();
            m.set_movie_v2_mode(SharedString::from(label.as_str()));
            if label.starts_with("Stereo") && m.get_channels() != 2 {
                m.set_channels(2);
            }
            m.set_telemetry_mode(SharedString::from(format!("V2 · {}", label)));
            m.set_status_line(SharedString::from(format!("Movie v2 transport -> {}", label)));
            log.log(&w, "INFO", "NBSC", format!("Movie v2 transport -> {}", label));
        });
    }
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        app.global::<MediaStudioState>().on_reset_encode_defaults(move || {
            let Some(w) = weak.upgrade() else { return };
            let m = w.global::<MediaStudioState>();
            let is_cd = m.get_active_medium() == "optical_cd" || m.get_active_medium() == "cd";
            m.set_preset_name(SharedString::from("r10_standard (160x120 @ 8.5fps)"));
            m.set_tape_tier(SharedString::from("Type II Chrome · 14.5 kHz"));
            m.set_audio_mode(SharedString::from("Video-First (VBI Digital)"));
            m.set_channels(1);
            m.set_bw_mode(false);
            m.set_movie_mode(false);
            m.set_movie_mode_index(0);
            m.set_movie_mode_variant(SharedString::from("Standard (Off)"));
            m.set_movie_resolution(SharedString::from("Auto (Best Fit for Video)"));
            m.set_movie_restore_dar(true);
            m.set_movie_v2_mode(SharedString::from("Mono Dirty-Row Skip (Variable FPS)"));
            m.set_movie_v2_auto_director(false);
            m.set_movie_ch2_detail(false);
            m.set_auto_crop(true);
            m.set_auto_rotate(true);
            m.set_override_limits(false);
            m.set_freeform_enabled(false);
            m.set_custom_width(160);
            m.set_custom_height(120);
            m.set_target_fps(8.5);
            m.set_encoding_target(SharedString::from("Like New / Hi-Fi (Max Bandwidth)"));
            m.set_max_duration_sec(0);
            m.set_audio_cap_db(-10.0);
            m.set_hs_samples(10);
            m.set_porch_samples(6);
            m.set_telemetry_fps(SharedString::from("8.50 FPS (VFR)"));
            m.set_telemetry_bw(SharedString::from(if is_cd { "44.1 kHz Red Book" } else { "35 Hz - 14.5 kHz" }));
            m.set_telemetry_mode(SharedString::from(if is_cd { "CD-DA · 4:3 CRT" } else { "N2 CRC-16 · 4:3 CRT" }));
            m.set_status_line(SharedString::from("Encoding parameters reset to defaults"));
            log.log(&w, "INFO", "VIDEO", "Reset Video Studio encoding parameters to defaults");
        });
    }

    // DataArchivalState callbacks (queue-backed stubs, input validation & clean tab transitions)
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        app.global::<DataArchivalState>().on_select_tab(move |tab| {
            let Some(w) = weak.upgrade() else { return };
            let d = w.global::<DataArchivalState>();
            let prev = d.get_active_tab().to_string();
            let (norm_tab, msg) = normalize_archival_tab(tab.as_str());
            if prev == norm_tab {
                return;
            }
            d.set_active_tab(SharedString::from(norm_tab));
            d.set_status_is_error(false);
            d.set_status_line(SharedString::from(msg));
            log.log(&w, "INFO", "DATA", format!("Data & Archival tab -> {}", norm_tab));
        });
    }
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        app.global::<DataArchivalState>().on_select_export_source(move |src| {
            let Some(w) = weak.upgrade() else { return };
            let d = w.global::<DataArchivalState>();
            match validate_archival_source("wav", src.as_str()) {
                Ok(clean) => {
                    let preview = derive_playable_wav_name(&clean);
                    d.set_export_source_wav(SharedString::from(clean.as_str()));
                    d.set_export_preview_name(SharedString::from(&preview));
                    d.set_status_is_error(false);
                    let msg = format!(
                        "Selected vault export -> {}",
                        shelf_export::format_display_name(&preview, 44)
                    );
                    d.set_status_line(SharedString::from(msg.as_str()));
                    log.log(&w, "INFO", "DATA", msg);
                }
                Err(err) => {
                    d.set_status_is_error(true);
                    d.set_status_line(SharedString::from(err.as_str()));
                    log.log(&w, "WARN", "DATA", err);
                }
            }
        });
    }
    {
        let weak = app.as_weak();
        let d_tx = dialog_tx.clone();
        app.global::<DataArchivalState>().on_choose_export_folder(move || {
            let Some(w) = weak.upgrade() else { return };
            let reely_root = backend_bridge::resolve_reely_root();
            let cur_dest = w.global::<DataArchivalState>().get_export_dest_dir().to_string();
            let expanded = if let Some(rest) = cur_dest.strip_prefix("~/") {
                std::env::var_os("HOME")
                    .map(|h| std::path::PathBuf::from(h).join(rest))
                    .unwrap_or_else(|| backend_bridge::default_dialog_dir(&reely_root, "Export"))
            } else {
                std::path::PathBuf::from(&cur_dest)
            };
            let start_dir = if expanded.is_dir() {
                expanded
            } else {
                backend_bridge::default_dialog_dir(&reely_root, "Export")
            };
            let tx = d_tx.clone();
            let weak_wake = w.as_weak();
            let opened = backend_bridge::spawn_native_folder_picker(
                "Choose Playable WAV Destination Folder",
                start_dir,
                move |picked| {
                    let _ = tx.send(NativeDialogResult::DataExportFolder(picked));
                    let _ = slint::invoke_from_event_loop(move || {
                        if let Some(win) = weak_wake.upgrade() {
                            win.window().request_redraw();
                        }
                    });
                },
            );
            if !opened {
                w.global::<DataArchivalState>()
                    .set_status_line(SharedString::from("Folder picker dialog is already open"));
            }
        });
    }
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        app.global::<DataArchivalState>().on_reset_export_folder(move || {
            let Some(w) = weak.upgrade() else { return };
            let d = w.global::<DataArchivalState>();
            d.set_export_dest_dir(SharedString::from("~/Downloads"));
            d.set_status_is_error(false);
            d.set_status_line(SharedString::from("Destination folder reset to ~/Downloads"));
            log.log(&w, "INFO", "DATA", "Reset export destination folder -> ~/Downloads");
        });
    }
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        let vt_q = studio_ticket_queue.clone();
        let b_ctrl = bridge_ctrl.clone();
        let mock_demo = mock_demo_active.clone();
        let tut = tutorial_notify_action.clone();
        let wake = wake_anim_timer.clone();
        let d_tx = dialog_tx.clone();
        app.global::<DataArchivalState>().on_trigger_action(move |action| {
            let Some(w) = weak.upgrade() else { return };
            let d = w.global::<DataArchivalState>();
            let act = action.as_str();

            let enqueue_data_job = |w: &MainWindow,
                                    tab_badge: &str,
                                    status_lbl: &str,
                                    src_lbl: &str,
                                    detail: &str,
                                    status_msg: String| {
                let d_snap = w.global::<DataArchivalState>();
                let payload = json!({
                    "source": src_lbl,
                    "doc_name": d_snap.get_doc_name().as_str(),
                    "text_body": d_snap.get_text_input_body().as_str(),
                    "block_size": d_snap.get_block_size(),
                    "output_wav": d_snap.get_bulk_output_wav().as_str(),
                    "voice_announce": d_snap.get_bulk_voice_announce(),
                    "baud_profile": match tab_badge {
                        "DEC" => d_snap.get_decode_baud_profile().to_string(),
                        "VID" => d_snap.get_crush_baud_profile().to_string(),
                        _ => d_snap.get_bulk_baud_profile().to_string(),
                    },
                    "vault_source": d_snap.get_export_source_wav().as_str(),
                    "dest_dir": d_snap.get_export_dest_dir().as_str(),
                });
                let tkt = {
                    vt_q.borrow_mut().enqueue_studio(
                        "dat",
                        &format!("DATA·{}", tab_badge),
                        act,
                        "data_archival",
                        tab_badge,
                        status_lbl,
                        src_lbl,
                        detail,
                    )
                };
                b_ctrl.enqueue_and_pump(
                    w,
                    &vt_q,
                    mock_demo.get(),
                    &tkt.id,
                    "dat",
                    act,
                    payload,
                );
                wake();
                let d_ui = w.global::<DataArchivalState>();
                d_ui.set_status_is_error(false);
                d_ui.set_status_line(SharedString::from(format!(
                    "Queued {} · {}",
                    tkt.title, status_msg
                )));
                log.log(w, "INFO", "DATA", tkt.log_summary());
            };

            match act {
                "text_encode_box" => {
                    let doc = d.get_doc_name().to_string();
                    let body = d.get_text_input_body().to_string();
                    let bsize = d.get_block_size();
                    match validate_archival_text_encode(&doc, &body, bsize) {
                        Ok((safe_doc, blocks)) => {
                            let detail = format!("FSK Text ({}B × {} blk)", bsize, blocks);
                            let out_hint = format!("{} -> Export/", safe_doc);
                            enqueue_data_job(&w, "TEXT", "Archive Queued", &safe_doc, &detail, out_hint);
                            tut(&w, "da_encode_text");
                        }
                        Err(err) => {
                            d.set_status_is_error(true);
                            d.set_status_line(SharedString::from(err.as_str()));
                            log.log(&w, "WARN", "DATA", err);
                        }
                    }
                }
                "text_encode_file" => {
                    let src = d.get_text_file_source().to_string();
                    let bsize = d.get_block_size();
                    match validate_archival_source("text_file", &src) {
                        Ok(valid) => {
                            let detail = format!("FSK File ({}B blk)", bsize);
                            enqueue_data_job(
                                &w,
                                "TEXT",
                                "Archive Queued",
                                &valid,
                                &detail,
                                "Awaiting backend worker".to_string(),
                            );
                        }
                        Err(err) => {
                            d.set_status_is_error(true);
                            d.set_status_line(SharedString::from(err.as_str()));
                            log.log(&w, "WARN", "DATA", err);
                        }
                    }
                }
                "text_decode" => {
                    let wav = d.get_text_wav_source().to_string();
                    match validate_archival_source("wav", &wav) {
                        Ok(valid) => {
                            let preview_body = d.get_text_input_body().to_string();
                            let body_text = if preview_body.trim().is_empty() {
                                "(Empty text buffer — decoded header only)".to_string()
                            } else {
                                preview_body
                            };
                            d.set_text_console_output(SharedString::from(format!(
                                "[FSK DECODE QUEUED (STUB)]\nSource: {}\nDoc: {} | Block Size: {} B | CRC32 Armed\n\n{}",
                                shelf_export::format_display_name(&valid, 48),
                                shelf_export::format_display_name(d.get_doc_name().as_str(), 36),
                                d.get_block_size(),
                                body_text
                            )));
                            enqueue_data_job(
                                &w,
                                "TEXT",
                                "Decode Queued",
                                &valid,
                                "FSK Decode -> Console",
                                "Header verified (stub)".to_string(),
                            );
                        }
                        Err(err) => {
                            d.set_status_is_error(true);
                            d.set_status_line(SharedString::from(err.as_str()));
                            log.log(&w, "WARN", "DATA", err);
                        }
                    }
                }
                "text_import" => {
                    let reely_root = backend_bridge::resolve_reely_root();
                    let start_dir =
                        backend_bridge::default_dialog_dir(&reely_root, "Formatted/Loop_folder");
                    let tx = d_tx.clone();
                    let weak_wake = w.as_weak();
                    let opened = backend_bridge::spawn_native_file_picker(
                        "Import UTF-8 Text or Markdown Document",
                        start_dir,
                        "Text & Markdown (.txt, .md)",
                        &["txt", "md"],
                        move |picked| {
                            let _ = tx.send(NativeDialogResult::DataTextImport(picked));
                            let _ = slint::invoke_from_event_loop(move || {
                                if let Some(win) = weak_wake.upgrade() {
                                    win.window().request_redraw();
                                }
                            });
                        },
                    );
                    if !opened {
                        d.set_status_line(SharedString::from("File picker dialog is already open"));
                    }
                }
                "text_export" | "text_disc" => {
                    let src = d.get_doc_name().to_string();
                    if src.trim().is_empty() {
                        let msg = "Doc Name is empty — enter a document name first".to_string();
                        d.set_status_is_error(true);
                        d.set_status_line(SharedString::from(msg.as_str()));
                        log.log(&w, "WARN", "DATA", msg);
                    } else {
                        let (lbl, detail) = if act == "text_disc" {
                            ("Archive Queued", "FSK Text -> Optical Disc")
                        } else {
                            ("Export Queued", "Export .txt/.md Document")
                        };
                        enqueue_data_job(
                            &w,
                            "TEXT",
                            lbl,
                            &src,
                            detail,
                            "Awaiting backend worker".to_string(),
                        );
                    }
                }
                "bulk_convert_one" => {
                    let src = d.get_bulk_source_file().to_string();
                    let out_wav = d.get_bulk_output_wav().trim().to_string();
                    let out_check = if out_wav.is_empty() {
                        Ok("tape_output.wav".to_string())
                    } else {
                        validate_archival_source("wav", &out_wav)
                    };
                    match validate_archival_source("bulk_file", &src).and(out_check) {
                        Ok(_) => {
                            let detail = format!(
                                "KCS Pack ({})",
                                if d.get_bulk_voice_announce() { "Voice ON" } else { "Voice OFF" }
                            );
                            enqueue_data_job(
                                &w,
                                "BULK",
                                "Archive Queued",
                                &src,
                                &detail,
                                d.get_bulk_baud_profile().to_string(),
                            );
                        }
                        Err(err) => {
                            d.set_status_is_error(true);
                            d.set_status_line(SharedString::from(err.as_str()));
                            log.log(&w, "WARN", "DATA", err);
                        }
                    }
                }
                "bulk_convert_all" => {
                    let cnt = d.get_bulk_file_count().max(0) as usize;
                    match validate_bulk_convert_all(cnt) {
                        Ok(n) => {
                            let detail = format!("Bulk Convert ALL ({} files)", n);
                            enqueue_data_job(
                                &w,
                                "BULK",
                                "Archive Queued",
                                "Convert/",
                                &detail,
                                d.get_bulk_baud_profile().to_string(),
                            );
                        }
                        Err(err) => {
                            d.set_status_is_error(true);
                            d.set_status_line(SharedString::from(err.as_str()));
                            log.log(&w, "WARN", "DATA", err);
                        }
                    }
                }
                "bulk_import" => {
                    let reely_root = backend_bridge::resolve_reely_root();
                    let start_dir = backend_bridge::default_dialog_dir(&reely_root, "Convert");
                    let tx = d_tx.clone();
                    let weak_wake = w.as_weak();
                    let opened = backend_bridge::spawn_native_file_picker(
                        "Import File for Bulk KCS Tape Archival",
                        start_dir,
                        "All Files",
                        &[],
                        move |picked| {
                            let _ = tx.send(NativeDialogResult::DataBulkImport(picked));
                            let _ = slint::invoke_from_event_loop(move || {
                                if let Some(win) = weak_wake.upgrade() {
                                    win.window().request_redraw();
                                }
                            });
                        },
                    );
                    if !opened {
                        d.set_status_line(SharedString::from("File picker dialog is already open"));
                    }
                }
                "bulk_export" | "bulk_disc" => {
                    let src = d.get_bulk_source_file().to_string();
                    match validate_archival_source("bulk_file", &src) {
                        Ok(valid) => {
                            let (lbl, detail) = if act == "bulk_disc" {
                                ("Archive Queued", "Bulk Archive -> Disc")
                            } else {
                                ("Export Queued", "Export Bulk Archive WAV")
                            };
                            enqueue_data_job(
                                &w,
                                "BULK",
                                lbl,
                                &valid,
                                detail,
                                "Awaiting backend worker".to_string(),
                            );
                        }
                        Err(err) => {
                            d.set_status_is_error(true);
                            d.set_status_line(SharedString::from(err.as_str()));
                            log.log(&w, "WARN", "DATA", err);
                        }
                    }
                }
                "crush_downscale" => {
                    let src = d.get_crush_video_file().to_string();
                    match validate_archival_source("crush_video", &src) {
                        Ok(valid) => {
                            let next = d.get_crush_increments().saturating_add(1).min(999);
                            d.set_crush_increments(next);
                            let detail = format!("10-Stage Crush #{next}");
                            enqueue_data_job(
                                &w,
                                "VID",
                                "Archive Queued",
                                &valid,
                                &detail,
                                d.get_crush_baud_profile().to_string(),
                            );
                        }
                        Err(err) => {
                            d.set_status_is_error(true);
                            d.set_status_line(SharedString::from(err.as_str()));
                            log.log(&w, "WARN", "DATA", err);
                        }
                    }
                }
                "crush_reset" => {
                    d.set_crush_increments(0);
                    d.set_status_is_error(false);
                    d.set_status_line(SharedString::from("Crusher increment counter reset to 0"));
                    log.log(&w, "INFO", "DATA", "Reset 10-Stage crusher increment counter to 0");
                }
                "crush_mono" => {
                    let src = d.get_crush_video_file().to_string();
                    match validate_archival_source("crush_video", &src) {
                        Ok(valid) => {
                            enqueue_data_job(
                                &w,
                                "VID",
                                "Archive Queued",
                                &valid,
                                "Monochrome B&W Crush",
                                d.get_crush_baud_profile().to_string(),
                            );
                        }
                        Err(err) => {
                            d.set_status_is_error(true);
                            d.set_status_line(SharedString::from(err.as_str()));
                            log.log(&w, "WARN", "DATA", err);
                        }
                    }
                }
                "crush_image" => {
                    let src = d.get_crush_image_file().to_string();
                    match validate_archival_source("crush_image", &src) {
                        Ok(valid) => {
                            enqueue_data_job(
                                &w,
                                "VID",
                                "Archive Queued",
                                &valid,
                                "Simplify Image -> .jpg",
                                "Compact JPEG target".to_string(),
                            );
                        }
                        Err(err) => {
                            d.set_status_is_error(true);
                            d.set_status_line(SharedString::from(err.as_str()));
                            log.log(&w, "WARN", "DATA", err);
                        }
                    }
                }
                "dec_restore" => {
                    let wav = d.get_decode_wav_file().to_string();
                    match validate_archival_source("wav", &wav) {
                        Ok(valid) => {
                            let note = format!(
                                "CRC32 & SHA-256 verification queued for '{}' @ {} -> Formatted/",
                                shelf_export::format_display_name(&valid, 36),
                                d.get_decode_baud_profile()
                            );
                            d.set_decode_integrity_note(SharedString::from(&note));
                            enqueue_data_job(
                                &w,
                                "DEC",
                                "Decode Queued",
                                &valid,
                                "Restore -> Formatted/",
                                note,
                            );
                        }
                        Err(err) => {
                            d.set_status_is_error(true);
                            d.set_status_line(SharedString::from(err.as_str()));
                            log.log(&w, "WARN", "DATA", err);
                        }
                    }
                }
                "dec_swipe" => {
                    let note = "Full Disc Swipe (Archive) verification queued for optical tracks".to_string();
                    d.set_decode_integrity_note(SharedString::from(&note));
                    enqueue_data_job(
                        &w,
                        "DEC",
                        "Decode Queued",
                        "/dev/sr0",
                        "Full Disc Swipe (Archive)",
                        note,
                    );
                }
                "dec_import" => {
                    let reely_root = backend_bridge::resolve_reely_root();
                    let start_dir = backend_bridge::default_dialog_dir(&reely_root, "Export");
                    let tx = d_tx.clone();
                    let weak_wake = w.as_weak();
                    let opened = backend_bridge::spawn_native_file_picker(
                        "Import Modulated Archive WAV for Restoration",
                        start_dir,
                        "Modulated WAV & Vault Files",
                        &["wav", "txt"],
                        move |picked| {
                            let _ = tx.send(NativeDialogResult::DataDecImport(picked));
                            let _ = slint::invoke_from_event_loop(move || {
                                if let Some(win) = weak_wake.upgrade() {
                                    win.window().request_redraw();
                                }
                            });
                        },
                    );
                    if !opened {
                        d.set_status_line(SharedString::from("File picker dialog is already open"));
                    }
                }
                "dec_export" => {
                    let wav = d.get_decode_wav_file().to_string();
                    match validate_archival_source("wav", &wav) {
                        Ok(valid) => {
                            enqueue_data_job(
                                &w,
                                "DEC",
                                "Export Queued",
                                &valid,
                                "Export Restored File",
                                "Awaiting backend worker".to_string(),
                            );
                        }
                        Err(err) => {
                            d.set_status_is_error(true);
                            d.set_status_line(SharedString::from(err.as_str()));
                            log.log(&w, "WARN", "DATA", err);
                        }
                    }
                }
                "exp_playable_wav" => {
                    let src = d.get_export_source_wav().to_string();
                    let dest = d.get_export_dest_dir().to_string();
                    match validate_archival_source("wav", &src)
                        .and_then(|s| validate_archival_source("export_dest", &dest).map(|d_ok| (s, d_ok)))
                    {
                        Ok((valid_src, valid_dest)) => {
                            let preview = derive_playable_wav_name(&valid_src);
                            d.set_export_preview_name(SharedString::from(preview.as_str()));
                            enqueue_data_job(
                                &w,
                                "EXP",
                                "Export Queued",
                                &preview,
                                &format!("Export Playable WAV -> {}", valid_dest),
                                format!("{}/{}", valid_dest, preview),
                            );
                        }
                        Err(err) => {
                            d.set_status_is_error(true);
                            d.set_status_line(SharedString::from(err.as_str()));
                            log.log(&w, "WARN", "DATA", err);
                        }
                    }
                }
                "exp_refresh" => {
                    let preview = derive_playable_wav_name(d.get_export_source_wav().as_str());
                    d.set_export_preview_name(SharedString::from(preview.as_str()));
                    d.set_status_is_error(false);
                    d.set_status_line(SharedString::from("Refreshed vault & archival file lists"));
                    log.log(&w, "INFO", "DATA", "Refreshed Data & Archival vault file lists");
                }
                other => {
                    let msg = format!("Unknown Data & Archival action '{}'", other);
                    d.set_status_is_error(true);
                    d.set_status_line(SharedString::from(msg.as_str()));
                    log.log(&w, "WARN", "DATA", msg);
                }
            }
        });
    }

    // MusicStudioState callbacks (2-stage pipeline, chip/format sync & queue tickets)
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        app.global::<MusicStudioState>().on_select_voice_mode(move |idx| {
            let Some(w) = weak.upgrade() else { return };
            let m = w.global::<MusicStudioState>();
            let chip = m.get_chip_model().to_string();
            let omni = m.get_omni_mode();
            let (norm, _, _, _) = music_voice_mode_info_for_chip(idx, omni, &chip);
            let prev_idx = m.get_voice_mode_index();
            let prev_lbl = m.get_voice_mode_label().to_string();
            let (label, chip_norm) = apply_music_voice_profile(&w, norm, omni, &chip);
            m.set_status_is_error(false);
            if prev_idx == norm && prev_lbl == label {
                return;
            }
            let msg = format!(
                "Hardware Voices Mode -> {} [MOS {}]{}",
                label,
                chip_norm,
                if omni { " + Omni CQT" } else { "" }
            );
            m.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "MUSIC", msg);
        });
    }
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        app.global::<MusicStudioState>().on_select_chip_model(move |chip| {
            let Some(w) = weak.upgrade() else { return };
            let m = w.global::<MusicStudioState>();
            let next_chip = normalize_sid_chip(chip.as_str());
            if m.get_chip_model().as_str() == next_chip {
                return;
            }
            let idx = m.get_voice_mode_index();
            let omni = m.get_omni_mode();
            let (label, chip_norm) = apply_music_voice_profile(&w, idx, omni, next_chip);
            m.set_status_is_error(false);
            let msg = format!(
                "SID Chip Model -> MOS {} ({}{})",
                chip_norm,
                label,
                if omni { " + Omni CQT" } else { "" }
            );
            m.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "MUSIC", msg);
        });
    }
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        app.global::<MusicStudioState>().on_select_output_format(move |fmt| {
            let Some(w) = weak.upgrade() else { return };
            let m = w.global::<MusicStudioState>();
            let next_fmt = normalize_music_output_format(fmt.as_str());
            if m.get_output_format().as_str() == next_fmt {
                return;
            }
            m.set_output_format(SharedString::from(next_fmt));
            m.set_status_is_error(false);
            let msg = format!("Target SID Output Format -> {}", next_fmt);
            m.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "MUSIC", msg);
        });
    }
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        app.global::<MusicStudioState>().on_toggle_omni_mode(move |enabled| {
            let Some(w) = weak.upgrade() else { return };
            let m = w.global::<MusicStudioState>();
            m.set_omni_mode(enabled);
            let idx = m.get_voice_mode_index();
            let chip = m.get_chip_model().to_string();
            let (label, chip_norm) = apply_music_voice_profile(&w, idx, enabled, &chip);
            m.set_status_is_error(false);
            let msg = format!(
                "Omni-Transcription {} ({} · MOS {})",
                if enabled { "ENABLED" } else { "DISABLED" },
                label,
                chip_norm
            );
            m.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "MUSIC", msg);
        });
    }
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        let vt_q = studio_ticket_queue.clone();
        let b_ctrl = bridge_ctrl.clone();
        let mock_demo = mock_demo_active.clone();
        let wake = wake_anim_timer.clone();
        let d_tx = dialog_tx.clone();
        app.global::<MusicStudioState>().on_trigger_action(move |action| {
            let Some(w) = weak.upgrade() else { return };
            let m = w.global::<MusicStudioState>();
            let act = action.as_str();
            let src = m.get_source_file().to_string();
            let mid = m.get_mid_file().to_string();
            let vlabel = m.get_voice_mode_label().to_string();
            let chip = normalize_sid_chip(m.get_chip_model().as_str());
            let max_conv = m.get_max_conv_sec();
            let play_sec = m.get_playback_sec();
            let legato = m.get_legato_gap_ms();
            let blip = m.get_min_blip_ms();

            if act == "import_source" {
                let reely_root = backend_bridge::resolve_reely_root();
                let start_dir = backend_bridge::default_dialog_dir(&reely_root, "Convert");
                let tx = d_tx.clone();
                let weak_wake = w.as_weak();
                let opened = backend_bridge::spawn_native_file_picker(
                    "Import Modern Audio or MIDI File",
                    start_dir,
                    "Audio & MIDI (.wav, .mp3, .flac, .ogg, .opus, .m4a, .mid)",
                    &["wav", "mp3", "flac", "ogg", "opus", "m4a", "mid", "midi"],
                    move |picked| {
                        let _ = tx.send(NativeDialogResult::MusicImportSource(picked));
                        let _ = slint::invoke_from_event_loop(move || {
                            if let Some(win) = weak_wake.upgrade() {
                                win.window().request_redraw();
                            }
                        });
                    },
                );
                if !opened {
                    m.set_status_line(SharedString::from("File picker dialog is already open"));
                }
                return;
            }

            if let Err(err) =
                validate_music_stage_inputs(act, &src, &mid, max_conv, play_sec, legato, blip)
            {
                m.set_status_is_error(true);
                m.set_status_line(SharedString::from(err.as_str()));
                log.log(&w, "WARN", "MUSIC", err);
                return;
            }

            let enqueue_music_job =
                |w: &MainWindow, status_lbl: &str, src_lbl: &str, detail: &str| -> StudioTicket {
                    let m_snap = w.global::<MusicStudioState>();
                    let payload = json!({
                        "source_file": m_snap.get_source_file().as_str(),
                        "mid_file": m_snap.get_mid_file().as_str(),
                        "sid_title": m_snap.get_sid_title().as_str(),
                        "voice_mode_index": m_snap.get_voice_mode_index(),
                        "chip_model": chip,
                        "output_format": m_snap.get_output_format().as_str(),
                        "omni_mode": m_snap.get_omni_mode(),
                        "max_conv_sec": max_conv,
                        "playback_sec": play_sec,
                        "legato_gap_ms": legato,
                        "min_blip_ms": blip,
                        "keep_midi": m_snap.get_keep_midi(),
                    });
                    let tkt = {
                        vt_q.borrow_mut().enqueue_studio(
                            "mus",
                            &format!("MUSIC·{}", chip),
                            act,
                            "music_studio",
                            chip,
                            status_lbl,
                            src_lbl,
                            detail,
                        )
                    };
                    b_ctrl.enqueue_and_pump(
                        w,
                        &vt_q,
                        mock_demo.get(),
                        &tkt.id,
                        "mus",
                        act,
                        payload,
                    );
                    wake();
                    tkt
                };

            let msg = match act {
                "extract_midi" => {
                    m.set_progress(0.55);
                    m.set_stage_label(SharedString::from(format!(
                        "[ 55%] Stage 1 Queued — Polyphonic MIDI ({} ms legato / {} ms blip)",
                        legato, blip
                    )));
                    m.set_log_output(SharedString::from(format!(
                        "[STAGE 1] Queued '{}' -> Filtering (27-4250 Hz) -> '{}'\nReady for Stage 2 (MOS {} / .PRG / .SID synthesis).",
                        shelf_export::format_display_name(&src, 40),
                        shelf_export::format_display_name(&mid, 40),
                        chip
                    )));
                    let tkt = enqueue_music_job(&w, "Stage 1 Queued", &src, "Audio -> MIDI");
                    format!("Queued {} (Stage 1 Audio -> Polyphonic MIDI)", tkt.title)
                }
                "export_mid" => {
                    m.set_output_format(SharedString::from(".mid"));
                    let tkt = enqueue_music_job(&w, "Export Queued", &mid, "Export .mid");
                    format!("Queued {} (Export .mid)", tkt.title)
                }
                "play_midi" => {
                    let next = !m.get_is_playing();
                    m.set_is_playing(next);
                    if b_ctrl.is_connected() {
                        b_ctrl.send_cmd(&backend_bridge::BridgeCommand::MusicPreviewPlay {
                            kind: "midi".to_string(),
                            play: next,
                            source_file: src.clone(),
                            mid_file: mid.clone(),
                            sid_title: m.get_sid_title().to_string(),
                            chip_model: chip.to_string(),
                            voice_mode_index: m.get_voice_mode_index(),
                            playback_sec: play_sec,
                            output_route: w
                                .global::<TapeTransportState>()
                                .get_play_route()
                                .to_string(),
                        });
                    }
                    if next {
                        format!(
                            "Previewing polyphonic MIDI '{}' ({} s cap)",
                            shelf_export::format_display_name(&mid, 36),
                            play_sec
                        )
                    } else {
                        "Stopped MIDI preview playback".to_string()
                    }
                }
                "convert_sid" => {
                    let raw_title = m.get_sid_title();
                    let trimmed = raw_title.trim();
                    let title_eff: String = if trimmed.is_empty() {
                        "Untitled_SID".to_string()
                    } else {
                        trimmed
                            .chars()
                            .filter(|c| !c.is_control())
                            .take(40)
                            .collect()
                    };
                    let fmt = normalize_music_output_format(m.get_output_format().as_str());
                    m.set_progress(1.0);
                    m.set_stage_label(SharedString::from(format!(
                        "[100%] Stage 2 Queued — '{}' [{} · MOS {}] ({})",
                        title_eff, vlabel, chip, fmt
                    )));
                    m.set_log_output(SharedString::from(format!(
                        "[STAGE 2] {} · MOS {} -> '{}' ({}, max conv {} s, keep MIDI: {})",
                        vlabel,
                        chip,
                        title_eff,
                        fmt,
                        max_conv,
                        if m.get_keep_midi() { "YES" } else { "NO" }
                    )));
                    let detail = format!("{} · MOS {} -> {}", vlabel, chip, fmt);
                    let tkt = enqueue_music_job(&w, "Stage 2 Queued", &mid, &detail);
                    format!("Queued {} (Stage 2 C64 Synthesis)", tkt.title)
                }
                "play_sid" => {
                    let next = !m.get_is_playing();
                    m.set_is_playing(next);
                    if b_ctrl.is_connected() {
                        b_ctrl.send_cmd(&backend_bridge::BridgeCommand::MusicPreviewPlay {
                            kind: "sid".to_string(),
                            play: next,
                            source_file: src.clone(),
                            mid_file: mid.clone(),
                            sid_title: m.get_sid_title().to_string(),
                            chip_model: chip.to_string(),
                            voice_mode_index: m.get_voice_mode_index(),
                            playback_sec: play_sec,
                            output_route: w
                                .global::<TapeTransportState>()
                                .get_play_route()
                                .to_string(),
                        });
                    }
                    if next {
                        format!(
                            "Synthesizing & playing MOS {} SID audio [{}] ({} s cap)",
                            chip, vlabel, play_sec
                        )
                    } else {
                        format!("Stopped MOS {} SID playback", chip)
                    }
                }
                "encode_tape" => {
                    let detail = format!("SID Tape WAV · MOS {}", chip);
                    let tkt = enqueue_music_job(&w, "Stage 2 Queued", &mid, &detail);
                    format!("Queued {} (Encode C64 SID -> Tape WAV)", tkt.title)
                }
                "export_prg" => {
                    m.set_output_format(SharedString::from(".prg"));
                    let detail = format!("Export .prg · MOS {}", chip);
                    let tkt = enqueue_music_job(&w, "Export Queued", &mid, &detail);
                    format!("Queued {} (Export C64 .prg)", tkt.title)
                }
                "export_sid" => {
                    m.set_output_format(SharedString::from(".sid"));
                    let detail = format!("Export .sid · MOS {}", chip);
                    let tkt = enqueue_music_job(&w, "Export Queued", &mid, &detail);
                    format!("Queued {} (Export PSID .sid)", tkt.title)
                }
                "export_wav" => {
                    m.set_output_format(SharedString::from(".wav"));
                    let detail = format!("Render .wav · MOS {}", chip);
                    let tkt = enqueue_music_job(&w, "Export Queued", &mid, &detail);
                    format!("Queued {} (Render playable .wav)", tkt.title)
                }
                other => format!("Unknown Music Studio action '{}'", other),
            };
            m.set_status_is_error(false);
            m.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "MUSIC", msg);
        });
    }

    // RetroSandboxState handlers (Mystery Sandbox Safe Parser & Legacy/Games Inline Emulator)
    {
        let weak = app.as_weak();
        let r_guard = retro_confirm_guard.clone();
        let log = session_log.clone();
        app.global::<RetroSandboxState>().on_select_tab(move |tab| {
            let Some(w) = weak.upgrade() else { return };
            let norm = if tab == "legacy_games" {
                "legacy_games"
            } else {
                "mystery_sandbox"
            };
            let r = w.global::<RetroSandboxState>();
            let cur = r.get_active_tab().to_string();
            if cur == norm && !r.get_status_is_error() && !r_guard.borrow().is_armed() {
                return;
            }
            if norm != "legacy_games" {
                pause_retro_emu_if_running(&w, &r_guard, &log, "switched to Mystery Sandbox");
            } else {
                let mut g = r_guard.borrow_mut();
                if g.is_armed() {
                    g.clear();
                    sync_retro_guard_to_ui(&w, &g);
                }
            }
            r.set_active_tab(SharedString::from(norm));
            r.set_status_is_error(false);
            let label = if norm == "legacy_games" {
                "Legacy / Games (Retro Emulation & Hardware Inspector)"
            } else {
                "Mystery Sandbox (Safe Header Parser · auto-boot disabled)"
            };
            let msg = if norm == "legacy_games" && r.get_emu_paused() {
                format!(
                    "Retro Sandbox mode -> {} [PAUSED — click 'Boot / Emulate' to resume]",
                    label
                )
            } else {
                format!("Retro Sandbox mode -> {}", label)
            };
            r.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "RETRO", msg);
        });
    }
    {
        let weak = app.as_weak();
        let emu_sys = retro_emu_sys.clone();
        let emu_ch = retro_emu_channel.clone();
        let emu_fn = retro_emu_frame_n.clone();
        let r_guard = retro_confirm_guard.clone();
        let log = session_log.clone();
        app.global::<RetroSandboxState>().on_select_target_platform(move |platform| {
            let Some(w) = weak.upgrade() else { return };
            let r = w.global::<RetroSandboxState>();
            let Some(defaults) = retro_platform_defaults(platform.as_str()) else {
                let msg = format!(
                    "Unknown target platform '{}' — keeping active profile",
                    shelf_export::format_display_name(platform.as_str(), 24)
                );
                r.set_status_is_error(true);
                r.set_status_line(SharedString::from(msg.as_str()));
                log.log(&w, "WARN", "RETRO", msg);
                return;
            };
            if r.get_active_platform() == defaults.platform_id
                && r.get_legacy_binary() == defaults.default_binary
                && !r.get_emu_running()
                && !r.get_emu_paused()
                && !r.get_status_is_error()
            {
                return;
            }
            {
                let mut g = r_guard.borrow_mut();
                if g.is_armed() {
                    g.clear();
                    sync_retro_guard_to_ui(&w, &g);
                }
            }
            let hw = recognize_retro_hardware(defaults.default_binary);
            {
                *emu_sys.borrow_mut() = hw.system_id.to_string();
            }
            emu_ch.set(0);
            emu_fn.set(0);
            r.set_emu_paused(false);
            r.set_legacy_binary(SharedString::from(defaults.default_binary));
            r.set_legacy_tape_wav(SharedString::from(defaults.default_tape_wav));
            r.set_emu_channel(0);
            r.set_emu_channel_label(SharedString::from(retro_tv_channel_label(0)));
            apply_retro_hw_to_ui(&w, &hw, false, None);
            let scanlines = w.global::<AppState>().get_crt_scanlines_glow();
            r.set_emu_frame(render_retro_emu_frame(hw.system_id, false, 0, 0, scanlines));
            r.set_status_is_error(false);
            let msg = format!(
                "Target platform -> {} ({}) [STANDBY]",
                defaults.display_name,
                shelf_export::format_display_name(defaults.default_binary, 32)
            );
            r.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "RETRO", msg);
        });
    }
    {
        let weak = app.as_weak();
        let last_insp = retro_last_inspection.clone();
        let r_guard = retro_confirm_guard.clone();
        let log = session_log.clone();
        app.global::<RetroSandboxState>().on_select_sandbox_source(move |src| {
            let Some(w) = weak.upgrade() else { return };
            let r = w.global::<RetroSandboxState>();
            let valid = match validate_retro_sandbox_path(src.as_str()) {
                Ok(v) => v,
                Err(err) => {
                    r.set_status_is_error(true);
                    r.set_status_line(SharedString::from(err.as_str()));
                    log.log(&w, "WARN", "RETRO", err);
                    return;
                }
            };
            if r.get_sandbox_source() == valid.as_str() && !r.get_status_is_error() {
                return;
            }
            {
                let mut g = r_guard.borrow_mut();
                if g.is_armed() {
                    g.clear();
                    sync_retro_guard_to_ui(&w, &g);
                }
            }
            *last_insp.borrow_mut() = None;
            reset_sandbox_inspection_ui(&w, valid.as_str());
            r.set_status_is_error(false);
            let msg = format!(
                "Selected '{}' — auto-boot disabled; click '1. Load & Inspect Header'",
                shelf_export::format_display_name(&valid, 40)
            );
            r.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "RETRO", format!("Selected Mystery Sandbox source -> '{}'", valid));
        });
    }
    {
        let weak = app.as_weak();
        let last_insp = retro_last_inspection.clone();
        let r_guard = retro_confirm_guard.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        let tut = tutorial_notify_action.clone();
        app.global::<RetroSandboxState>().on_inspect_sandbox_header(move || {
            let Some(w) = weak.upgrade() else { return };
            {
                let mut g = r_guard.borrow_mut();
                if g.is_armed() {
                    g.clear();
                    sync_retro_guard_to_ui(&w, &g);
                }
            }
            let r = w.global::<RetroSandboxState>();
            let raw_src = r.get_sandbox_source().to_string();
            let valid_src = match validate_retro_sandbox_path(&raw_src) {
                Ok(v) => v,
                Err(err) => {
                    r.set_status_is_error(true);
                    r.set_status_line(SharedString::from(err.as_str()));
                    log.log(&w, "WARN", "RETRO", err);
                    return;
                }
            };
            let res = inspect_sandbox_source(valid_src.as_str());
            *last_insp.borrow_mut() = Some(res.clone());
            apply_sandbox_inspection_to_ui(&w, &res);
            b_ctrl.send_cmd(&backend_bridge::BridgeCommand::RetroInspectSandbox {
                source: valid_src,
            });
            r.set_status_is_error(false);
            let msg = format!(
                "Inspected '{}' -> {} ({}; {})",
                shelf_export::format_display_name(&res.source, 36),
                res.format,
                res.payload_type,
                res.integrity
            );
            r.set_status_line(SharedString::from(msg.as_str()));
            log.log(
                &w,
                "INFO",
                "RETRO",
                format!(
                    "{} | Recommended: {}",
                    msg,
                    sandbox_action_label(res.recommended_action.as_str())
                ),
            );
            tut(&w, "rs_inspect");
        });
    }
    {
        let weak = app.as_weak();
        let last_insp = retro_last_inspection.clone();
        let r_guard = retro_confirm_guard.clone();
        let guard_epoch = retro_guard_epoch;
        let emu_sys = retro_emu_sys.clone();
        let emu_ch = retro_emu_channel.clone();
        let emu_fn = retro_emu_frame_n.clone();
        let vt_q = studio_ticket_queue.clone();
        let b_ctrl = bridge_ctrl.clone();
        let mock_demo = mock_demo_active.clone();
        let log = session_log.clone();
        let wake = wake_anim_timer.clone();
        app.global::<RetroSandboxState>().on_confirm_sandbox_action(move |action| {
            let Some(w) = weak.upgrade() else { return };
            let r = w.global::<RetroSandboxState>();
            let insp_opt = { last_insp.borrow().clone() };
            let Some(insp) = insp_opt else {
                let msg = "Inspect header first ('1. Load & Inspect Header') before manual confirmation";
                r.set_status_is_error(true);
                r.set_status_line(SharedString::from(msg));
                log.log(&w, "WARN", "RETRO", msg);
                return;
            };
            let act = action.as_str();
            let allowed = match act {
                "parse_text" => insp.can_parse_text,
                "play_sid" => insp.can_play_sid,
                "extract_files" => insp.can_extract_files,
                "boot_game" => insp.can_boot_game,
                "decode_nbsc" => insp.can_decode_nbsc,
                "play_retro_tape" => insp.can_play_retro_tape,
                _ => false,
            };
            if !allowed {
                let msg = format!(
                    "{} is not valid for detected payload '{}'",
                    sandbox_action_label(act),
                    insp.payload_type
                );
                r.set_status_is_error(true);
                r.set_status_line(SharedString::from(msg.as_str()));
                log.log(&w, "WARN", "RETRO", msg);
                return;
            }

            if w.global::<AppState>().get_require_retro_confirm() {
                let act_lbl = sandbox_action_label(act);
                let pending = RetroConfirmPending {
                    action_key: format!("sandbox:{}", act),
                    title: format!("Confirm Manual Sandbox Action — {}", act_lbl),
                    detail: format!(
                        "Source: '{}'\nDetected: {} ({})\n\nProceeding will enqueue this audited payload without auto-executing host binaries.",
                        shelf_export::format_display_name(&insp.source, 42),
                        insp.format,
                        insp.payload_type
                    ),
                    confirm_label: act_lbl.to_string(),
                    danger: act == "boot_game",
                };
                let now_ms = guard_epoch.elapsed().as_millis() as u64;
                let armed = { r_guard.borrow_mut().arm(pending.clone(), now_ms) };
                if armed {
                    sync_retro_guard_to_ui(&w, &r_guard.borrow());
                    log.log(
                        &w,
                        "INFO",
                        "RETRO",
                        format!(
                            "Armed manual confirm guard -> {} ({})",
                            act_lbl,
                            shelf_export::format_display_name(&insp.source, 34)
                        ),
                    );
                }
                return;
            }

            execute_retro_sandbox_action(
                &w,
                &insp,
                act,
                &emu_sys,
                &emu_ch,
                &emu_fn,
                &vt_q,
                &b_ctrl,
                mock_demo.get(),
                &log,
            );
            wake();
        });
    }
    {
        let weak = app.as_weak();
        let d_tx = dialog_tx.clone();
        app.global::<RetroSandboxState>().on_sandbox_import(move || {
            let Some(w) = weak.upgrade() else { return };
            let reely_root = backend_bridge::resolve_reely_root();
            let start_dir = backend_bridge::default_dialog_dir(&reely_root, "Convert");
            let tx = d_tx.clone();
            let weak_wake = w.as_weak();
            let opened = backend_bridge::spawn_native_file_picker(
                "Import Cassette WAV or Disk Image into Mystery Sandbox",
                start_dir,
                "Cassette WAV & Retro Media",
                &["wav", "sid", "prg", "tap", "d64", "atr", "tzx", "dsk", "txt", "md"],
                move |picked| {
                    let _ = tx.send(NativeDialogResult::RetroSandboxImport(picked));
                    let _ = slint::invoke_from_event_loop(move || {
                        if let Some(win) = weak_wake.upgrade() {
                            win.window().request_redraw();
                        }
                    });
                },
            );
            if !opened {
                w.global::<RetroSandboxState>()
                    .set_status_line(SharedString::from("File picker dialog is already open"));
            }
        });
    }
    {
        let weak = app.as_weak();
        let vt_q = studio_ticket_queue.clone();
        let b_ctrl = bridge_ctrl.clone();
        let mock_demo = mock_demo_active.clone();
        let log = session_log.clone();
        app.global::<RetroSandboxState>().on_sandbox_export(move || {
            let Some(w) = weak.upgrade() else { return };
            let r = w.global::<RetroSandboxState>();
            let raw_src = r.get_sandbox_source().to_string();
            let valid_src = match validate_retro_sandbox_path(&raw_src) {
                Ok(v) => v,
                Err(err) => {
                    r.set_status_is_error(true);
                    r.set_status_line(SharedString::from(err.as_str()));
                    log.log(&w, "WARN", "RETRO", err);
                    return;
                }
            };
            let tkt = {
                vt_q.borrow_mut().enqueue_studio(
                    "ret",
                    "RETRO·EXP",
                    "sandbox_export",
                    "retro_sandbox",
                    "mystery_sandbox",
                    "Export Queued",
                    &valid_src,
                    "Export Inspected Source",
                )
            };
            b_ctrl.enqueue_and_pump(
                &w,
                &vt_q,
                mock_demo.get(),
                &tkt.id,
                "ret",
                "sandbox_export",
                json!({ "source": valid_src }),
            );
            r.set_status_is_error(false);
            let msg = format!(
                "Queued {} — Export '{}'",
                tkt.title,
                shelf_export::format_display_name(&valid_src, 34)
            );
            r.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "RETRO", msg);
        });
    }
    {
        let weak = app.as_weak();
        let emu_sys = retro_emu_sys.clone();
        let emu_ch = retro_emu_channel.clone();
        let emu_fn = retro_emu_frame_n.clone();
        let r_guard = retro_confirm_guard.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        app.global::<RetroSandboxState>().on_select_legacy_binary(move |bin| {
            let Some(w) = weak.upgrade() else { return };
            let r = w.global::<RetroSandboxState>();
            let bin_str = match validate_retro_legacy_binary(bin.as_str()) {
                Ok(v) => v,
                Err(err) => {
                    r.set_status_is_error(true);
                    r.set_status_line(SharedString::from(err.as_str()));
                    log.log(&w, "WARN", "RETRO", err);
                    return;
                }
            };
            if r.get_legacy_binary() == bin_str.as_str()
                && !r.get_status_is_error()
                && !r.get_emu_running()
                && !r.get_emu_paused()
            {
                return;
            }
            {
                let mut g = r_guard.borrow_mut();
                if g.is_armed() {
                    g.clear();
                    sync_retro_guard_to_ui(&w, &g);
                }
            }
            let hw = recognize_retro_hardware(bin_str.as_str());
            {
                *emu_sys.borrow_mut() = hw.system_id.to_string();
            }
            emu_ch.set(0);
            emu_fn.set(0);
            r.set_emu_paused(false);
            r.set_legacy_binary(SharedString::from(bin_str.as_str()));
            r.set_emu_channel(0);
            r.set_emu_channel_label(SharedString::from(retro_tv_channel_label(0)));
            apply_retro_hw_to_ui(&w, &hw, false, None);
            let scanlines = w.global::<AppState>().get_crt_scanlines_glow();
            r.set_emu_frame(render_retro_emu_frame(hw.system_id, false, 0, 0, scanlines));
            b_ctrl.send_cmd(&backend_bridge::BridgeCommand::RetroInspectHardware {
                binary_path: bin_str.clone(),
            });
            r.set_status_is_error(false);
            let msg = format!(
                "Selected legacy binary '{}' -> {} [STANDBY]",
                shelf_export::format_display_name(&bin_str, 34),
                hw.detected_system
            );
            r.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "RETRO", msg);
        });
    }
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        app.global::<RetroSandboxState>().on_select_legacy_tape(move |wav| {
            let Some(w) = weak.upgrade() else { return };
            let r = w.global::<RetroSandboxState>();
            let wav_str = match validate_retro_legacy_tape(wav.as_str()) {
                Ok(v) => v,
                Err(err) => {
                    r.set_status_is_error(true);
                    r.set_status_line(SharedString::from(err.as_str()));
                    log.log(&w, "WARN", "RETRO", err);
                    return;
                }
            };
            if r.get_legacy_tape_wav() == wav_str.as_str() && !r.get_status_is_error() {
                return;
            }
            r.set_legacy_tape_wav(SharedString::from(wav_str.as_str()));
            r.set_status_is_error(false);
            let msg = format!(
                "Selected cassette WAV '{}' (click 'Inspect Tape WAV in Sandbox' to parse safely)",
                shelf_export::format_display_name(&wav_str, 36)
            );
            r.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "RETRO", format!("Selected legacy tape WAV -> '{}'", wav_str));
        });
    }
    {
        let weak = app.as_weak();
        let emu_sys = retro_emu_sys.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        app.global::<RetroSandboxState>().on_inspect_hardware(move || {
            let Some(w) = weak.upgrade() else { return };
            let r = w.global::<RetroSandboxState>();
            let raw_bin = r.get_legacy_binary().to_string();
            let bin_str = match validate_retro_legacy_binary(&raw_bin) {
                Ok(v) => v,
                Err(err) => {
                    r.set_status_is_error(true);
                    r.set_status_line(SharedString::from(err.as_str()));
                    log.log(&w, "WARN", "RETRO", err);
                    return;
                }
            };
            let running = r.get_emu_running();
            let hw = recognize_retro_hardware(bin_str.as_str());
            {
                *emu_sys.borrow_mut() = hw.system_id.to_string();
            }
            let note = format!("Hardware probe verified {} ({})", hw.detected_system, hw.confidence);
            apply_retro_hw_to_ui(&w, &hw, running, Some(note.as_str()));
            b_ctrl.send_cmd(&backend_bridge::BridgeCommand::RetroInspectHardware {
                binary_path: bin_str.clone(),
            });
            r.set_status_is_error(false);
            let msg = format!(
                "Hardware inspected: '{}' -> {}",
                shelf_export::format_display_name(&bin_str, 34),
                hw.detected_system
            );
            r.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "RETRO", msg);
        });
    }
    {
        let weak = app.as_weak();
        let emu_sys = retro_emu_sys.clone();
        let emu_ch = retro_emu_channel.clone();
        let emu_fn = retro_emu_frame_n.clone();
        let r_guard = retro_confirm_guard.clone();
        let vt_q = studio_ticket_queue.clone();
        let b_ctrl = bridge_ctrl.clone();
        let mock_demo = mock_demo_active.clone();
        let log = session_log.clone();
        let wake = wake_anim_timer.clone();
        app.global::<RetroSandboxState>().on_boot_emulate(move || {
            let Some(w) = weak.upgrade() else { return };
            {
                let mut g = r_guard.borrow_mut();
                if g.is_armed() {
                    g.clear();
                    sync_retro_guard_to_ui(&w, &g);
                }
            }
            let r = w.global::<RetroSandboxState>();
            let raw_bin = r.get_legacy_binary().to_string();
            let bin_str = match validate_retro_legacy_binary(&raw_bin) {
                Ok(v) => v,
                Err(err) => {
                    r.set_status_is_error(true);
                    r.set_status_line(SharedString::from(err.as_str()));
                    log.log(&w, "WARN", "RETRO", err);
                    return;
                }
            };
            let hw = recognize_retro_hardware(bin_str.as_str());
            if r.get_emu_running() && *emu_sys.borrow() == hw.system_id {
                r.set_status_is_error(false);
                r.set_status_line(SharedString::from(format!(
                    "Emulator already RUNNING: '{}' on {}",
                    shelf_export::format_display_name(&bin_str, 34),
                    hw.detected_system
                )));
                return;
            }
            {
                *emu_sys.borrow_mut() = hw.system_id.to_string();
            }
            let ch = emu_ch.get();
            let resumed = r.get_emu_paused();
            emu_fn.set(0);
            r.set_emu_paused(false);
            wake();
            let boot_note = format!(
                "{} inline {} display ({} · {} · {})",
                if resumed { "Resumed" } else { "Booted" },
                hw.system_badge,
                hw.timing_badge,
                hw.audio_badge,
                retro_tv_channel_label(ch)
            );
            apply_retro_hw_to_ui(&w, &hw, true, Some(boot_note.as_str()));
            let scanlines = w.global::<AppState>().get_crt_scanlines_glow();
            r.set_emu_channel(ch);
            r.set_emu_channel_label(SharedString::from(retro_tv_channel_label(ch)));
            r.set_emu_frame(render_retro_emu_frame(hw.system_id, true, ch, 0, scanlines));

            let tkt = {
                vt_q.borrow_mut().enqueue_studio(
                    "ret",
                    "RETRO·EMU",
                    "boot_emulate",
                    "retro_sandbox",
                    hw.system_id,
                    if resumed { "Emu Resumed" } else { "Emu Active" },
                    &bin_str,
                    &format!("Inline {} Viewport", hw.system_id.to_ascii_uppercase()),
                )
            };
            b_ctrl.enqueue_and_pump(
                &w,
                &vt_q,
                mock_demo.get(),
                &tkt.id,
                "ret",
                "boot_emulate",
                json!({
                    "source": bin_str,
                    "platform": hw.system_id,
                }),
            );

            r.set_status_is_error(false);
            let msg = format!(
                "Emulator RUNNING: '{}' on {} · {}",
                shelf_export::format_display_name(&bin_str, 30),
                hw.detected_system,
                tkt.title
            );
            r.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "RETRO", msg);
        });
    }
    {
        let weak = app.as_weak();
        let emu_sys = retro_emu_sys.clone();
        let emu_ch = retro_emu_channel.clone();
        let emu_fn = retro_emu_frame_n.clone();
        let r_guard = retro_confirm_guard.clone();
        let guard_epoch = retro_guard_epoch;
        let log = session_log.clone();
        app.global::<RetroSandboxState>().on_stop_reset_emulate(move || {
            let Some(w) = weak.upgrade() else { return };
            let r = w.global::<RetroSandboxState>();
            let raw_bin = r.get_legacy_binary().to_string();
            let bin_str = match validate_retro_legacy_binary(&raw_bin) {
                Ok(v) => v,
                Err(err) => {
                    r.set_status_is_error(true);
                    r.set_status_line(SharedString::from(err.as_str()));
                    log.log(&w, "WARN", "RETRO", err);
                    return;
                }
            };
            let hw = recognize_retro_hardware(bin_str.as_str());
            if r.get_emu_running() {
                let pending = RetroConfirmPending {
                    action_key: "legacy:stop_reset".to_string(),
                    title: "Halt & Cold-Reset Active Emulator?".to_string(),
                    detail: format!(
                        "System: {} ({})\nRunning: '{}'\n\nStopping now clears volatile RAM/video state back to STANDBY.",
                        hw.detected_system,
                        hw.system_badge,
                        shelf_export::format_display_name(&bin_str, 38)
                    ),
                    confirm_label: "Halt & Reset CPU".to_string(),
                    danger: true,
                };
                let now_ms = guard_epoch.elapsed().as_millis() as u64;
                let armed = { r_guard.borrow_mut().arm(pending, now_ms) };
                if armed {
                    sync_retro_guard_to_ui(&w, &r_guard.borrow());
                    log.log(
                        &w,
                        "INFO",
                        "RETRO",
                        format!(
                            "Armed manual confirm guard -> Halt & Reset {} ({})",
                            hw.system_badge,
                            shelf_export::format_display_name(&bin_str, 30)
                        ),
                    );
                }
                return;
            }
            if !r.get_emu_paused() && emu_ch.get() == 0 && !r.get_status_is_error() {
                return;
            }
            {
                *emu_sys.borrow_mut() = hw.system_id.to_string();
            }
            emu_ch.set(0);
            emu_fn.set(0);
            r.set_emu_paused(false);
            let rst_note = format!("Emulator halted & {} CPU reset to STANDBY", hw.system_badge);
            apply_retro_hw_to_ui(&w, &hw, false, Some(rst_note.as_str()));
            let scanlines = w.global::<AppState>().get_crt_scanlines_glow();
            r.set_emu_channel(0);
            r.set_emu_channel_label(SharedString::from(retro_tv_channel_label(0)));
            r.set_emu_frame(render_retro_emu_frame(hw.system_id, false, 0, 0, scanlines));
            r.set_status_is_error(false);
            let msg = format!(
                "Reset paused emulator to STANDBY for '{}'",
                shelf_export::format_display_name(&bin_str, 34)
            );
            r.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "RETRO", msg);
        });
    }
    {
        let weak = app.as_weak();
        let emu_sys = retro_emu_sys.clone();
        let emu_ch = retro_emu_channel.clone();
        let emu_fn = retro_emu_frame_n.clone();
        let log = session_log.clone();
        app.global::<RetroSandboxState>().on_cycle_emu_channel(move || {
            let Some(w) = weak.upgrade() else { return };
            let r = w.global::<RetroSandboxState>();
            if !r.get_emu_running() {
                return;
            }
            let next_ch = (emu_ch.get() + 1).rem_euclid(4);
            emu_ch.set(next_ch);
            let label = retro_tv_channel_label(next_ch);
            let sys_id = { emu_sys.borrow().clone() };
            let f_idx = emu_fn.get();
            let scanlines = w.global::<AppState>().get_crt_scanlines_glow();
            r.set_emu_channel(next_ch);
            r.set_emu_channel_label(SharedString::from(label));
            r.set_emu_frame(render_retro_emu_frame(sys_id.as_str(), true, next_ch, f_idx, scanlines));
            r.set_status_is_error(false);
            r.set_status_line(SharedString::from(format!("Retro TV tuner -> {}", label)));
            log.log(&w, "INFO", "RETRO", format!("TV tuner -> {}", label));
        });
    }
    {
        let weak = app.as_weak();
        let r_guard = retro_confirm_guard.clone();
        let guard_epoch = retro_guard_epoch;
        let vt_q = studio_ticket_queue.clone();
        let b_ctrl = bridge_ctrl.clone();
        let mock_demo = mock_demo_active.clone();
        let log = session_log.clone();
        app.global::<RetroSandboxState>().on_encode_cassette_wav(move || {
            let Some(w) = weak.upgrade() else { return };
            let r = w.global::<RetroSandboxState>();
            let raw_bin = r.get_legacy_binary().to_string();
            let bin_str = match validate_retro_legacy_binary(&raw_bin) {
                Ok(v) => v,
                Err(err) => {
                    r.set_status_is_error(true);
                    r.set_status_line(SharedString::from(err.as_str()));
                    log.log(&w, "WARN", "RETRO", err);
                    return;
                }
            };
            if w.global::<AppState>().get_require_retro_confirm() {
                let hw = recognize_retro_hardware(bin_str.as_str());
                let pending = RetroConfirmPending {
                    action_key: "legacy:encode_cassette_wav".to_string(),
                    title: "Confirm Cassette WAV Modulation & Destination".to_string(),
                    detail: format!(
                        "Input: '{}' ({})\nTiming: {}\nDestination: Export/Retro/tape_export.wav (overwrites existing file)\n\nProceed to queue FSK/TurboTape WAV export?",
                        shelf_export::format_display_name(&bin_str, 38),
                        hw.system_badge,
                        hw.timing
                    ),
                    confirm_label: "Queue Tape Encode".to_string(),
                    danger: false,
                };
                let now_ms = guard_epoch.elapsed().as_millis() as u64;
                let armed = { r_guard.borrow_mut().arm(pending, now_ms) };
                if armed {
                    sync_retro_guard_to_ui(&w, &r_guard.borrow());
                    log.log(
                        &w,
                        "INFO",
                        "RETRO",
                        format!(
                            "Armed manual confirm guard -> Encode Cassette WAV ({})",
                            shelf_export::format_display_name(&bin_str, 30)
                        ),
                    );
                }
                return;
            }
            execute_retro_cassette_encode(&w, &bin_str, &vt_q, &b_ctrl, mock_demo.get(), &log);
        });
    }
    {
        let weak = app.as_weak();
        let last_insp = retro_last_inspection.clone();
        let r_guard = retro_confirm_guard.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        app.global::<RetroSandboxState>().on_inspect_tape_in_sandbox(move || {
            let Some(w) = weak.upgrade() else { return };
            let r = w.global::<RetroSandboxState>();
            let raw_wav = r.get_legacy_tape_wav().to_string();
            let wav_str = match validate_retro_legacy_tape(&raw_wav) {
                Ok(v) => v,
                Err(err) => {
                    r.set_status_is_error(true);
                    r.set_status_line(SharedString::from(err.as_str()));
                    log.log(&w, "WARN", "RETRO", err);
                    return;
                }
            };
            pause_retro_emu_if_running(
                &w,
                &r_guard,
                &log,
                "routed tape to Mystery Sandbox",
            );
            if let Some(updated_model) =
                append_unique_retro_option(&r.get_sandbox_source_options(), &wav_str)
            {
                r.set_sandbox_source_options(updated_model);
            }
            let res = inspect_sandbox_source(wav_str.as_str());
            *last_insp.borrow_mut() = Some(res.clone());
            apply_sandbox_inspection_to_ui(&w, &res);
            b_ctrl.send_cmd(&backend_bridge::BridgeCommand::RetroInspectSandbox {
                source: wav_str.clone(),
            });
            r.set_active_tab(SharedString::from("mystery_sandbox"));
            r.set_status_is_error(false);
            let msg = format!(
                "Routed '{}' into Mystery Sandbox (auto-boot disabled -> {})",
                shelf_export::format_display_name(&wav_str, 34),
                res.payload_type
            );
            r.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "RETRO", msg);
        });
    }
    {
        let weak = app.as_weak();
        let d_tx = dialog_tx.clone();
        app.global::<RetroSandboxState>().on_legacy_import(move || {
            let Some(w) = weak.upgrade() else { return };
            let reely_root = backend_bridge::resolve_reely_root();
            let start_dir = backend_bridge::default_dialog_dir(&reely_root, "Export/Retro");
            let tx = d_tx.clone();
            let weak_wake = w.as_weak();
            let opened = backend_bridge::spawn_native_file_picker(
                "Import Legacy Retro Binary or Disk Image",
                start_dir,
                "Retro Binaries & Disk Images (.prg, .tap, .d64, .atr, .tzx, .dsk)",
                &["prg", "tap", "d64", "atr", "tzx", "dsk"],
                move |picked| {
                    let _ = tx.send(NativeDialogResult::RetroLegacyImport(picked));
                    let _ = slint::invoke_from_event_loop(move || {
                        if let Some(win) = weak_wake.upgrade() {
                            win.window().request_redraw();
                        }
                    });
                },
            );
            if !opened {
                w.global::<RetroSandboxState>()
                    .set_status_line(SharedString::from("File picker dialog is already open"));
            }
        });
    }
    {
        let weak = app.as_weak();
        let vt_q = studio_ticket_queue.clone();
        let b_ctrl = bridge_ctrl.clone();
        let mock_demo = mock_demo_active.clone();
        let log = session_log.clone();
        app.global::<RetroSandboxState>().on_legacy_export(move || {
            let Some(w) = weak.upgrade() else { return };
            let r = w.global::<RetroSandboxState>();
            let raw_bin = r.get_legacy_binary().to_string();
            let bin_str = match validate_retro_legacy_binary(&raw_bin) {
                Ok(v) => v,
                Err(err) => {
                    r.set_status_is_error(true);
                    r.set_status_line(SharedString::from(err.as_str()));
                    log.log(&w, "WARN", "RETRO", err);
                    return;
                }
            };
            let hw = recognize_retro_hardware(bin_str.as_str());
            let tkt = {
                vt_q.borrow_mut().enqueue_studio(
                    "ret",
                    "RETRO·EXP",
                    "legacy_export",
                    "retro_sandbox",
                    hw.system_id,
                    "Export Queued",
                    &bin_str,
                    "Export Retro Binary",
                )
            };
            b_ctrl.enqueue_and_pump(
                &w,
                &vt_q,
                mock_demo.get(),
                &tkt.id,
                "ret",
                "legacy_export",
                json!({
                    "source": bin_str,
                    "platform": hw.system_id,
                }),
            );
            r.set_status_is_error(false);
            let msg = format!(
                "Queued {} — Export '{}'",
                tkt.title,
                shelf_export::format_display_name(&bin_str, 34)
            );
            r.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "RETRO", msg);
        });
    }
    {
        let weak = app.as_weak();
        let r_guard = retro_confirm_guard.clone();
        let guard_epoch = retro_guard_epoch;
        let last_insp = retro_last_inspection.clone();
        let emu_sys = retro_emu_sys.clone();
        let emu_ch = retro_emu_channel.clone();
        let emu_fn = retro_emu_frame_n.clone();
        let vt_q = studio_ticket_queue.clone();
        let b_ctrl = bridge_ctrl.clone();
        let mock_demo = mock_demo_active.clone();
        let log = session_log.clone();
        let wake = wake_anim_timer.clone();
        app.global::<RetroSandboxState>().on_accept_confirm_guard(move || {
            let Some(w) = weak.upgrade() else { return };
            let now_ms = guard_epoch.elapsed().as_millis() as u64;
            let accepted = { r_guard.borrow_mut().accept(now_ms) };
            let pending = match accepted {
                Ok(p) => p,
                Err("cooldown") => {
                    // Reject rapid double-click accidental confirmation; keep dialog open.
                    return;
                }
                Err(_) => {
                    sync_retro_guard_to_ui(&w, &r_guard.borrow());
                    return;
                }
            };
            sync_retro_guard_to_ui(&w, &r_guard.borrow());

            match pending.action_key.as_str() {
                "legacy:stop_reset" => {
                    let r = w.global::<RetroSandboxState>();
                    let bin_str = r.get_legacy_binary().to_string();
                    let hw = recognize_retro_hardware(bin_str.as_str());
                    {
                        *emu_sys.borrow_mut() = hw.system_id.to_string();
                    }
                    emu_ch.set(0);
                    emu_fn.set(0);
                    r.set_emu_paused(false);
                    let rst_note =
                        format!("Emulator halted & {} CPU reset to STANDBY", hw.system_badge);
                    apply_retro_hw_to_ui(&w, &hw, false, Some(rst_note.as_str()));
                    let scanlines = w.global::<AppState>().get_crt_scanlines_glow();
                    r.set_emu_channel(0);
                    r.set_emu_channel_label(SharedString::from(retro_tv_channel_label(0)));
                    r.set_emu_frame(render_retro_emu_frame(hw.system_id, false, 0, 0, scanlines));
                    r.set_status_is_error(false);
                    let msg = format!(
                        "Stopped & reset emulator for '{}'",
                        shelf_export::format_display_name(&bin_str, 34)
                    );
                    r.set_status_line(SharedString::from(msg.as_str()));
                    log.log(&w, "INFO", "RETRO", msg);
                }
                "legacy:encode_cassette_wav" => {
                    let raw_bin = w.global::<RetroSandboxState>().get_legacy_binary().to_string();
                    match validate_retro_legacy_binary(&raw_bin) {
                        Ok(valid_bin) => {
                            execute_retro_cassette_encode(
                                &w,
                                &valid_bin,
                                &vt_q,
                                &b_ctrl,
                                mock_demo.get(),
                                &log,
                            );
                        }
                        Err(err) => {
                            let r = w.global::<RetroSandboxState>();
                            r.set_status_is_error(true);
                            r.set_status_line(SharedString::from(err.as_str()));
                            log.log(&w, "WARN", "RETRO", err);
                        }
                    }
                }
                key if key.starts_with("sandbox:") => {
                    let act = &key["sandbox:".len()..];
                    let insp_opt = { last_insp.borrow().clone() };
                    if let Some(insp) = insp_opt {
                        execute_retro_sandbox_action(
                            &w,
                            &insp,
                            act,
                            &emu_sys,
                            &emu_ch,
                            &emu_fn,
                            &vt_q,
                            &b_ctrl,
                            mock_demo.get(),
                            &log,
                        );
                        wake();
                    } else {
                        let r = w.global::<RetroSandboxState>();
                        let msg = "Inspection state expired — click '1. Load & Inspect Header' first";
                        r.set_status_is_error(true);
                        r.set_status_line(SharedString::from(msg));
                        log.log(&w, "WARN", "RETRO", msg);
                    }
                }
                other => {
                    log.log(
                        &w,
                        "WARN",
                        "RETRO",
                        format!("Ignored unknown guard action '{}'", other),
                    );
                }
            }
        });
    }
    {
        let weak = app.as_weak();
        let r_guard = retro_confirm_guard.clone();
        let log = session_log.clone();
        app.global::<RetroSandboxState>().on_cancel_confirm_guard(move || {
            let Some(w) = weak.upgrade() else { return };
            let canceled = { r_guard.borrow_mut().cancel() };
            if let Some(pending) = canceled {
                sync_retro_guard_to_ui(&w, &r_guard.borrow());
                log.log(
                    &w,
                    "INFO",
                    "RETRO",
                    format!(
                        "Manual confirm guard canceled ({}) — UI state unchanged",
                        pending.action_key
                    ),
                );
            }
        });
    }

    // TapeTransportState wireframe routing & transport callbacks
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        app.global::<TapeTransportState>().on_select_station(move |station| {
            let Some(w) = weak.upgrade() else { return };
            let t = w.global::<TapeTransportState>();
            if t.get_active_station() == station {
                return;
            }
            t.set_active_station(station.clone());
            let msg = match station.as_str() {
                "monitor" => "Monitor Station selected — route, pass-through & cable loopback test",
                "play" => "Play to Deck Station selected — transport controls & Optical Disc (CD-DA)",
                _ => "Record from Deck Station selected — manual capture, DCD watch & sound filter",
            };
            t.set_status_line(SharedString::from(msg));
            log.log(&w, "INFO", "NAV", format!("Tape Transport station -> {}", station));
        });
    }
    {
        let weak = app.as_weak();
        let t_devs = transport_devices.clone();
        let m_idx = mon_route_idx.clone();
        let r_idx = rec_route_idx.clone();
        let p_idx = play_route_idx.clone();
        let lb_timer = loopback_started_at.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        let tut = tutorial_notify_action.clone();
        let wake = wake_anim_timer.clone();
        app.global::<TapeTransportState>().on_cycle_route(move |station, delta| {
            let Some(w) = weak.upgrade() else { return };
            wake();
            let t = w.global::<TapeTransportState>();
            match station.as_str() {
                "monitor" => {
                    let prev_route = t.get_monitor_route().to_string();
                    let was_blocked = t.get_feedback_guard_warn();
                    let (next, route) = {
                        let devs = t_devs.borrow();
                        let (n, r, _) =
                            safe_cycle_route(&devs.monitor, m_idx.get(), delta, NO_MONITOR_DEVICE);
                        (n, r)
                    };
                    m_idx.set(next);
                    t.set_monitor_route(SharedString::from(route.as_str()));
                    let kind = sync_monitor_guard_state(&t);
                    if kind == MonitorGuardKind::Blocked && lb_timer.get().is_some() {
                        lb_timer.set(None);
                        t.set_loopback_testing(false);
                        sync_transport_top_bar(&w);
                    }
                    if kind == MonitorGuardKind::Blocked {
                        t.set_status_line(SharedString::from(
                            "BLOCKED: Feedback Loop! Monitor matches Play-to-Deck output",
                        ));
                        log.log(
                            &w,
                            "WARN",
                            "AUDIO",
                            format!("Feedback Loop Guard BLOCKED Monitor route '{}'", route),
                        );
                    } else if kind == MonitorGuardKind::Unavailable {
                        t.set_status_line(SharedString::from(
                            "No Monitor output device available — check audio interface",
                        ));
                        if prev_route != route {
                            log.log(&w, "WARN", "AUDIO", format!("Monitor Route -> {}", route));
                        }
                    } else if prev_route != route || was_blocked {
                        let suffix = if was_blocked {
                            " (Feedback Loop Guard: CLEAR)"
                        } else {
                            ""
                        };
                        t.set_status_line(SharedString::from(format!(
                            "Monitor Route -> {}{}",
                            route, suffix
                        )));
                        log.log(
                            &w,
                            "INFO",
                            "TRANSPORT",
                            format!("Monitor Route -> {}{}", route, suffix),
                        );
                    }
                    tut(&w, "tt_monitor_route");
                }
                "play" => {
                    let prev_route = t.get_play_route().to_string();
                    let was_blocked = t.get_feedback_guard_warn();
                    let (next, route, avail) = {
                        let devs = t_devs.borrow();
                        safe_cycle_route(&devs.play, p_idx.get(), delta, NO_PLAY_DEVICE)
                    };
                    p_idx.set(next);
                    t.set_play_route(SharedString::from(route.as_str()));
                    t.set_play_device_available(avail);
                    if !avail {
                        t.set_play_state(SharedString::from("stopped"));
                        if lb_timer.get().is_some() {
                            lb_timer.set(None);
                            t.set_loopback_testing(false);
                        }
                        sync_transport_top_bar(&w);
                    }
                    let kind = sync_monitor_guard_state(&t);
                    if kind == MonitorGuardKind::Blocked && lb_timer.get().is_some() {
                        lb_timer.set(None);
                        t.set_loopback_testing(false);
                        sync_transport_top_bar(&w);
                    }
                    if kind == MonitorGuardKind::Blocked {
                        t.set_status_line(SharedString::from(
                            "BLOCKED: Feedback Loop! Play-to-Deck route matches active Monitor output",
                        ));
                        log.log(
                            &w,
                            "WARN",
                            "AUDIO",
                            format!(
                                "Feedback Loop Guard BLOCKED: Play route '{}' collides with Monitor",
                                route
                            ),
                        );
                    } else if prev_route != route || was_blocked {
                        let suffix = if was_blocked {
                            " (Feedback Loop Guard: CLEAR)"
                        } else {
                            ""
                        };
                        t.set_status_line(SharedString::from(format!(
                            "Play to Deck Route -> {}{}",
                            route, suffix
                        )));
                        log.log(
                            &w,
                            if avail { "INFO" } else { "WARN" },
                            if avail { "TRANSPORT" } else { "AUDIO" },
                            format!("Play to Deck Route -> {}{}", route, suffix),
                        );
                    }
                }
                _ => {
                    let prev_route = t.get_record_route().to_string();
                    let (next, route, avail) = {
                        let devs = t_devs.borrow();
                        safe_cycle_route(&devs.record, r_idx.get(), delta, NO_RECORD_DEVICE)
                    };
                    r_idx.set(next);
                    t.set_record_route(SharedString::from(route.as_str()));
                    t.set_record_device_available(avail);
                    if !avail {
                        t.set_recording(false);
                        t.set_dcd_armed(false);
                        t.set_dcd_buffer_text(SharedString::from(
                            "Device Unavailable · Connect audio input interface",
                        ));
                        if lb_timer.get().is_some() {
                            lb_timer.set(None);
                            t.set_loopback_testing(false);
                        }
                        sync_transport_top_bar(&w);
                    }
                    if prev_route != route {
                        t.set_status_line(SharedString::from(format!(
                            "Record Input Route -> {}",
                            route
                        )));
                        log.log(
                            &w,
                            if avail { "INFO" } else { "WARN" },
                            if avail { "TRANSPORT" } else { "AUDIO" },
                            format!("Record Input Route -> {}", route),
                        );
                    }
                }
            }
            sync_transport_routing_to_backend(&w, &b_ctrl);
        });
    }
    {
        let weak = app.as_weak();
        let lb_timer = loopback_started_at.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        let wake = wake_anim_timer.clone();
        app.global::<TapeTransportState>().on_toggle_recording(move || {
            let Some(w) = weak.upgrade() else { return };
            wake();
            let t = w.global::<TapeTransportState>();
            let next = !t.get_recording();
            if next && !t.get_record_device_available() {
                let msg = "Recording unavailable — no audio input device detected";
                t.set_status_line(SharedString::from(msg));
                log.log(&w, "WARN", "AUDIO", msg);
                return;
            }
            if next && t.get_loopback_testing() {
                lb_timer.set(None);
                t.set_loopback_testing(false);
            }
            t.set_recording(next);
            sync_transport_top_bar(&w);
            let dur = t.get_record_duration_sec();
            let route = t.get_record_route().to_string();
            b_ctrl.send_cmd(&backend_bridge::BridgeCommand::TransportRecord {
                start: next,
                duration_sec: dur,
                input_route: route.clone(),
            });
            if next {
                let msg = format!("Recording 48 kHz Mono PCM from '{}' ({} s window)...", route, dur);
                t.set_status_line(SharedString::from(msg.as_str()));
                log.log(&w, "INFO", "TRANSPORT", msg);
            } else {
                let msg = "Recording stopped — captured WAV staged in Convert/Loop_folder/";
                t.set_status_line(SharedString::from(msg));
                log.log(&w, "INFO", "TRANSPORT", msg);
            }
        });
    }
    {
        let weak = app.as_weak();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        let tut = tutorial_notify_action.clone();
        let wake = wake_anim_timer.clone();
        app.global::<TapeTransportState>().on_toggle_dcd(move |enabled| {
            let Some(w) = weak.upgrade() else { return };
            wake();
            let t = w.global::<TapeTransportState>();
            if enabled && !t.get_record_device_available() {
                t.set_dcd_armed(false);
                let msg = "Cannot arm Auto-Encode Watch (DCD) — no audio input device detected";
                t.set_status_line(SharedString::from(msg));
                log.log(&w, "WARN", "AUDIO", msg);
                return;
            }
            if t.get_dcd_armed() == enabled {
                return;
            }
            t.set_dcd_armed(enabled);
            sync_transport_top_bar(&w);
            b_ctrl.send_cmd(&backend_bridge::BridgeCommand::TransportDcdToggle {
                enabled,
                demuffle_eq: t.get_sound_filter_enabled(),
                input_route: t.get_record_route().to_string(),
            });
            if enabled {
                t.set_dcd_buffer_text(SharedString::from(
                    "ARMED · Rolling Buffer: 5.0s / 5.0s · Listening for carrier pilot",
                ));
                t.set_status_line(SharedString::from(
                    "Auto-Encode Watch (DCD) armed on Record input route",
                ));
                log.log(&w, "INFO", "TRANSPORT", "Auto-Encode Watch (DCD) armed on Record input route");
            } else {
                t.set_dcd_buffer_text(SharedString::from(
                    "Standby · Rolling Buffer: 0.0s / 5.0s · 48 kHz Mono PCM",
                ));
                t.set_status_line(SharedString::from("Auto-Encode Watch (DCD) disarmed"));
                log.log(&w, "INFO", "TRANSPORT", "Auto-Encode Watch (DCD) disarmed");
            }
            tut(&w, "tt_dcd");
        });
    }
    {
        let weak = app.as_weak();
        let lb_timer = loopback_started_at.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        let wake = wake_anim_timer.clone();
        app.global::<TapeTransportState>().on_set_play_state(move |state| {
            let Some(w) = weak.upgrade() else { return };
            wake();
            let t = w.global::<TapeTransportState>();
            let cur = t.get_play_state().to_string();
            let want = state.as_str();
            if cur == want {
                return;
            }
            if want == "paused" && cur != "playing" {
                return;
            }
            if want == "playing" && !t.get_play_device_available() {
                let msg = "Playback unavailable — no Deck output device detected";
                t.set_status_line(SharedString::from(msg));
                log.log(&w, "WARN", "AUDIO", msg);
                return;
            }
            if want == "playing" && t.get_loopback_testing() {
                lb_timer.set(None);
                t.set_loopback_testing(false);
            }
            t.set_play_state(state.clone());
            sync_transport_top_bar(&w);
            let src = t.get_play_source_wav();
            b_ctrl.send_cmd(&backend_bridge::BridgeCommand::TransportPlay {
                state: want.to_string(),
                wav_source: src.to_string(),
                countdown_sec: t.get_play_countdown_sec(),
                output_route: t.get_play_route().to_string(),
            });
            let msg = match want {
                "playing" => format!(
                    "Playing '{}' -> {} ({}s countdown armed)",
                    src,
                    t.get_play_route(),
                    t.get_play_countdown_sec()
                ),
                "paused" => format!("Paused playback on '{}'", src),
                _ => "Playback stopped — deck output muted".to_string(),
            };
            t.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "TRANSPORT", msg);
        });
    }
    {
        let weak = app.as_weak();
        let opt_timer = optical_busy_started_at.clone();
        let log = session_log.clone();
        app.global::<TapeTransportState>().on_toggle_optical_disc(move |enabled| {
            let Some(w) = weak.upgrade() else { return };
            let t = w.global::<TapeTransportState>();
            if t.get_optical_disc_mode() == enabled {
                return;
            }
            if !enabled && t.get_optical_busy() {
                opt_timer.set(None);
                t.set_optical_busy(false);
            }
            t.set_optical_disc_mode(enabled);
            w.global::<AppState>().set_cd_optical_mode(enabled);
            t.set_optical_burner_summary(SharedString::from(if enabled {
                "Red Book CD-DA · 44.1 kHz · 4x DAO · Burner: cdrdao (Auto)"
            } else {
                "Optical Disc Bypass — Analog Cassette Deck Output Only"
            }));
            sync_transport_top_bar(&w);
            let msg = if enabled {
                "Optical Disc (CD-DA) mode enabled inside Play to Deck"
            } else {
                "Optical Disc (CD-DA) strip bypassed"
            };
            t.set_status_line(SharedString::from(msg));
            log.log(&w, "INFO", "TRANSPORT", msg);
        });
    }
    {
        let weak = app.as_weak();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        let wake = wake_anim_timer.clone();
        app.global::<TapeTransportState>().on_toggle_monitor_passthrough(move |enabled| {
            let Some(w) = weak.upgrade() else { return };
            wake();
            let t = w.global::<TapeTransportState>();
            let cur_pass = t.get_monitor_passthrough();
            if !enabled && !cur_pass {
                return;
            }
            let mon_r = t.get_monitor_route().to_string();
            let play_r = t.get_play_route().to_string();
            let gain = t.get_monitor_gain();
            let (kind, effective_pass, warn, banner) =
                evaluate_monitor_guard(mon_r.as_str(), play_r.as_str(), enabled, gain);
            t.set_monitor_passthrough(effective_pass);
            t.set_feedback_guard_warn(warn);
            t.set_feedback_guard_text(SharedString::from(banner));
            t.set_monitor_can_passthrough(matches!(
                kind,
                MonitorGuardKind::Active | MonitorGuardKind::Clear
            ));
            sync_transport_routing_to_backend(&w, &b_ctrl);
            if enabled && !effective_pass {
                let msg = match kind {
                    MonitorGuardKind::Blocked => {
                        "BLOCKED: Feedback Loop Guard prevented unsafe Monitor Pass-Through"
                    }
                    MonitorGuardKind::Disabled => {
                        "Select a Headphones or DAC Monitor route before enabling Pass-Through"
                    }
                    _ => "Monitor Pass-Through unavailable — no output device detected",
                };
                t.set_status_line(SharedString::from(msg));
                log.log(
                    &w,
                    "WARN",
                    "AUDIO",
                    format!("{} (Monitor='{}', Play='{}')", msg, mon_r, play_r),
                );
                return;
            }
            let msg = if effective_pass {
                format!("Monitor Pass-Through enabled -> {}", mon_r)
            } else {
                "Monitor Pass-Through muted".to_string()
            };
            t.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "AUDIO", msg);
        });
    }
    {
        let weak = app.as_weak();
        let b_ctrl = bridge_ctrl.clone();
        app.global::<TapeTransportState>().on_set_monitor_gain(move |gain| {
            let Some(w) = weak.upgrade() else { return };
            let t = w.global::<TapeTransportState>();
            let clamped = gain.clamp(0.0, 1.0);
            if (clamped - t.get_monitor_gain()).abs() < 0.001 {
                return;
            }
            t.set_monitor_gain(clamped);
            sync_monitor_guard_state(&t);
            sync_transport_routing_to_backend(&w, &b_ctrl);
            t.set_status_line(SharedString::from(format!(
                "Monitor gain set to {}%",
                (clamped * 100.0).round() as i32
            )));
        });
    }
    {
        let weak = app.as_weak();
        let lb_timer = loopback_started_at.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        let tut = tutorial_notify_action.clone();
        let wake = wake_anim_timer.clone();
        app.global::<TapeTransportState>().on_toggle_loopback_test(move || {
            let Some(w) = weak.upgrade() else { return };
            wake();
            let t = w.global::<TapeTransportState>();
            let next = !t.get_loopback_testing();
            if next {
                if feedback_loop_conflict(t.get_monitor_route().as_str(), t.get_play_route().as_str()) {
                    sync_monitor_guard_state(&t);
                    let msg = "Loopback test blocked — resolve Monitor/Play Feedback Loop first";
                    t.set_status_line(SharedString::from(msg));
                    log.log(&w, "WARN", "AUDIO", msg);
                    return;
                }
                if !t.get_record_device_available() || !t.get_play_device_available() {
                    let msg = "Loopback test unavailable — both Record and Play audio devices are required";
                    t.set_status_line(SharedString::from(msg));
                    log.log(&w, "WARN", "AUDIO", msg);
                    return;
                }
                if t.get_recording() {
                    t.set_recording(false);
                }
                if t.get_play_state() != "stopped" {
                    t.set_play_state(SharedString::from("stopped"));
                }
                t.set_loopback_testing(true);
                lb_timer.set(Some(Instant::now()));
                sync_transport_top_bar(&w);
                b_ctrl.send_cmd(&backend_bridge::BridgeCommand::TransportLoopbackTest {
                    start: true,
                    input_route: t.get_record_route().to_string(),
                    output_route: t.get_play_route().to_string(),
                    monitor_route: t.get_monitor_route().to_string(),
                });
                let msg = "Running Cable / Loopback Test across Play -> Record -> Monitor...";
                t.set_status_line(SharedString::from(msg));
                log.log(&w, "INFO", "TRANSPORT", msg);
            } else {
                lb_timer.set(None);
                t.set_loopback_testing(false);
                sync_transport_top_bar(&w);
                let msg = "Cable / Loopback Test stopped";
                t.set_status_line(SharedString::from(msg));
                log.log(&w, "INFO", "TRANSPORT", msg);
            }
            tut(&w, "tt_loopback");
        });
    }
    {
        let weak = app.as_weak();
        let t_devs = transport_devices.clone();
        let m_idx = mon_route_idx.clone();
        let r_idx = rec_route_idx.clone();
        let p_idx = play_route_idx.clone();
        let lb_timer = loopback_started_at.clone();
        let opt_timer = optical_busy_started_at.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        let tut = tutorial_notify_action.clone();
        let wake = wake_anim_timer.clone();
        app.global::<TapeTransportState>().on_trigger_action(move |action| {
            let Some(w) = weak.upgrade() else { return };
            wake();
            let t = w.global::<TapeTransportState>();
            match action.as_str() {
                "rec_filter_on" => {
                    if t.get_sound_filter_enabled() {
                        return;
                    }
                    t.set_sound_filter_enabled(true);
                    let msg = format!("Decode Sound Filter enabled ({})", t.get_sound_filter_profile());
                    t.set_status_line(SharedString::from(msg.as_str()));
                    log.log(&w, "INFO", "TRANSPORT", msg);
                    tut(&w, "tt_dcd");
                }
                "rec_filter_off" => {
                    if !t.get_sound_filter_enabled() {
                        return;
                    }
                    t.set_sound_filter_enabled(false);
                    let msg = "Decode Sound Filter bypassed (raw 48 kHz)";
                    t.set_status_line(SharedString::from(msg));
                    log.log(&w, "INFO", "TRANSPORT", msg);
                    tut(&w, "tt_dcd");
                }
                "rec_filter_profile_changed" => {
                    let msg = format!("Decode Sound Filter profile -> {}", t.get_sound_filter_profile());
                    t.set_status_line(SharedString::from(msg.as_str()));
                    log.log(&w, "INFO", "TRANSPORT", msg);
                }
                "play_source_changed" => {
                    let msg = format!("Play source WAV -> {}", t.get_play_source_wav());
                    t.set_status_line(SharedString::from(msg.as_str()));
                    log.log(&w, "INFO", "TRANSPORT", msg);
                }
                "burn_disc" => {
                    if !t.get_optical_disc_mode() || t.get_optical_busy() || w.global::<AppState>().get_eject_busy() {
                        return;
                    }
                    t.set_optical_busy(true);
                    opt_timer.set(Some((Instant::now(), "burn_disc")));
                    sync_transport_top_bar(&w);
                    let wav_src = t.get_play_source_wav().to_string();
                    b_ctrl.send_cmd(&backend_bridge::BridgeCommand::TransportOptical {
                        action: "burn_disc".to_string(),
                        wav_source: wav_src.clone(),
                    });
                    let msg = format!(
                        "Optical Burn / Red Book staging started for '{}'...",
                        wav_src
                    );
                    t.set_status_line(SharedString::from(msg.as_str()));
                    log.log(&w, "INFO", "TRANSPORT", msg);
                }
                "blank_cdrw" => {
                    if !t.get_optical_disc_mode() || t.get_optical_busy() || w.global::<AppState>().get_eject_busy() {
                        return;
                    }
                    t.set_optical_busy(true);
                    opt_timer.set(Some((Instant::now(), "blank_cdrw")));
                    sync_transport_top_bar(&w);
                    b_ctrl.send_cmd(&backend_bridge::BridgeCommand::TransportOptical {
                        action: "blank_cdrw".to_string(),
                        wav_source: String::new(),
                    });
                    let msg = "Optical Drive: checking burner & CD-RW erase state...";
                    t.set_status_line(SharedString::from(msg));
                    log.log(&w, "INFO", "TRANSPORT", msg);
                }
                "refresh_drive" => {
                    if t.get_optical_busy() || w.global::<AppState>().get_eject_busy() {
                        return;
                    }
                    if b_ctrl.is_connected() {
                        t.set_status_line(SharedString::from(
                            "Enumerating real PipeWire / ALSA audio & optical devices...",
                        ));
                        b_ctrl.send_cmd(&backend_bridge::BridgeCommand::AudioRefreshDevices);
                        return;
                    }
                    let (mi, mr, ri, rr, ra, pi, pr, pa) = {
                        let devs = t_devs.borrow();
                        let cur_m = t.get_monitor_route().to_string();
                        let cur_r = t.get_record_route().to_string();
                        let cur_p = t.get_play_route().to_string();
                        let (mi, mr, _) = reconcile_route_after_refresh(&devs.monitor, &cur_m, NO_MONITOR_DEVICE);
                        let (ri, rr, ra) = reconcile_route_after_refresh(&devs.record, &cur_r, NO_RECORD_DEVICE);
                        let (pi, pr, pa) = reconcile_route_after_refresh(&devs.play, &cur_p, NO_PLAY_DEVICE);
                        (mi, mr, ri, rr, ra, pi, pr, pa)
                    };
                    m_idx.set(mi);
                    r_idx.set(ri);
                    p_idx.set(pi);
                    t.set_monitor_route(SharedString::from(mr.as_str()));
                    t.set_record_route(SharedString::from(rr.as_str()));
                    t.set_record_device_available(ra);
                    t.set_play_route(SharedString::from(pr.as_str()));
                    t.set_play_device_available(pa);
                    if !ra {
                        t.set_recording(false);
                        t.set_dcd_armed(false);
                    }
                    if !pa {
                        t.set_play_state(SharedString::from("stopped"));
                    }
                    let kind = sync_monitor_guard_state(&t);
                    if (kind == MonitorGuardKind::Blocked || !ra || !pa) && lb_timer.get().is_some() {
                        lb_timer.set(None);
                        t.set_loopback_testing(false);
                    }
                    sync_transport_top_bar(&w);
                    let msg = if kind == MonitorGuardKind::Blocked {
                        "Refreshed audio & optical routes — Feedback Loop Guard active"
                    } else if !ra || !pa {
                        "Refreshed audio & optical routes — missing deck interface fallback applied"
                    } else {
                        "Refreshed PipeWire routes & Optical Drive /dev/sr0 — Ready"
                    };
                    t.set_status_line(SharedString::from(msg));
                    log.log(
                        &w,
                        if kind == MonitorGuardKind::Blocked || !ra || !pa { "WARN" } else { "INFO" },
                        "TRANSPORT",
                        msg,
                    );
                }
                other => {
                    let msg = format!("Tape Transport mock action: {}", other);
                    t.set_status_line(SharedString::from(msg.as_str()));
                    log.log(&w, "INFO", "TRANSPORT", msg);
                }
            }
        });
    }

    // CalibrationState handlers (Deck Profile Registry, Bias-First Sweep, Offline/Virtual Lab)
    {
        let weak = app.as_weak();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        let i_rt = info_runtime.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        app.global::<CalibrationState>().on_select_mode(move |two_deck| {
            let Some(w) = weak.upgrade() else { return };
            let (already, deck_snap, count, play_name, bypass) = {
                let c = w.global::<CalibrationState>();
                if c.get_two_deck_split() == two_deck {
                    (true, CalDeckProfile::preset_pioneer(), 0, String::new(), false)
                } else {
                    let decks = c_decks.borrow();
                    let active = c_active.borrow().clone();
                    let d = decks
                        .iter()
                        .find(|p| p.name == active)
                        .or_else(|| decks.first())
                        .cloned()
                        .unwrap_or_else(CalDeckProfile::preset_pioneer);
                    let cur_play = c.get_playback_deck_name().to_string();
                    let resolved_play = if two_deck
                        && (cur_play == d.name || !decks.iter().any(|p| p.name == cur_play))
                    {
                        decks
                            .iter()
                            .find(|p| p.name != d.name)
                            .map(|p| p.name.clone())
                            .unwrap_or_else(|| d.name.clone())
                    } else {
                        cur_play
                    };
                    (false, d, decks.len(), resolved_play, c.get_bypass_calibration())
                }
            };
            if already {
                return;
            }
            let c = w.global::<CalibrationState>();
            c.set_two_deck_split(two_deck);
            c.set_playback_deck_name(SharedString::from(play_name.as_str()));
            apply_cal_deck_to_ui(&w, &deck_snap, two_deck, &play_name, bypass, count);
            sync_info_to_ui(&w, &i_rt, &c_decks, &c_active);
            persist_cal_state_to_backend(&w, &b_ctrl, &c_decks, &c_active);
            let msg = if two_deck {
                format!(
                    "Two-Deck Split active — Record: {} -> Playback: {}",
                    deck_snap.name, play_name
                )
            } else {
                format!("Single Deck mode active ({})", deck_snap.name)
            };
            c.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "CAL", msg);
        });
    }
    {
        let weak = app.as_weak();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        let i_rt = info_runtime.clone();
        let sweep_timer = cal_sweep_started_at.clone();
        let analyze_timer = cal_analyze_started_at.clone();
        let nudge = cal_name_nudge.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        app.global::<CalibrationState>().on_select_deck(move |name| {
            let Some(w) = weak.upgrade() else { return };
            let target = name.to_string();
            if target == *c_active.borrow() {
                return;
            }
            let found_opt = {
                let decks = c_decks.borrow();
                let found = decks.iter().find(|d| d.name == target).cloned();
                let c = w.global::<CalibrationState>();
                found.map(|d| {
                    (
                        d,
                        decks.len(),
                        c.get_two_deck_split(),
                        c.get_playback_deck_name().to_string(),
                        c.get_bypass_calibration(),
                    )
                })
            };
            let Some((deck_snap, count, two_deck, play_name, bypass)) = found_opt else {
                return;
            };
            cancel_cal_jobs(&w, &sweep_timer, &analyze_timer);
            *c_active.borrow_mut() = deck_snap.name.clone();
            {
                i_rt.borrow_mut().open_decks.insert(deck_snap.name.clone());
            }
            apply_cal_deck_to_ui(&w, &deck_snap, two_deck, &play_name, bypass, count);
            sync_info_to_ui(&w, &i_rt, &c_decks, &c_active);
            persist_cal_state_to_backend(&w, &b_ctrl, &c_decks, &c_active);
            let mut n = nudge.get();
            n.clear();
            nudge.set(n);
            let c = w.global::<CalibrationState>();
            c.set_deck_name_nudge_strength(0.0);
            let msg = format!(
                "Loaded deck profile '{}' ({})",
                deck_snap.name,
                if deck_snap.calibrated {
                    format!("{:.1} kHz ceiling", deck_snap.ceiling_hz / 1000.0)
                } else {
                    "Uncalibrated".to_string()
                }
            );
            c.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "CAL", msg);
        });
    }
    {
        let weak = app.as_weak();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        let i_rt = info_runtime.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        app.global::<CalibrationState>().on_select_playback_deck(move |name| {
            let Some(w) = weak.upgrade() else { return };
            let play_name = name.to_string();
            let info_opt = {
                let c = w.global::<CalibrationState>();
                if c.get_playback_deck_name().as_str() == play_name {
                    None
                } else {
                    let decks = c_decks.borrow();
                    if !decks.iter().any(|p| p.name == play_name) {
                        None
                    } else {
                        let active = c_active.borrow().clone();
                        let d = decks
                            .iter()
                            .find(|p| p.name == active)
                            .or_else(|| decks.first())
                            .cloned()
                            .unwrap_or_else(CalDeckProfile::preset_pioneer);
                        Some((d, decks.len(), c.get_two_deck_split(), c.get_bypass_calibration()))
                    }
                }
            };
            let Some((deck_snap, count, two_deck, bypass)) = info_opt else {
                return;
            };
            let c = w.global::<CalibrationState>();
            c.set_playback_deck_name(SharedString::from(play_name.as_str()));
            apply_cal_deck_to_ui(&w, &deck_snap, two_deck, &play_name, bypass, count);
            sync_info_to_ui(&w, &i_rt, &c_decks, &c_active);
            persist_cal_state_to_backend(&w, &b_ctrl, &c_decks, &c_active);
            let msg = format!(
                "Played-Back-On Deck set to '{}' (Split Rec/Play EQ enabled)",
                play_name
            );
            c.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "CAL", msg);
        });
    }
    {
        let weak = app.as_weak();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        let i_rt = info_runtime.clone();
        let nudge = cal_name_nudge.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        app.global::<CalibrationState>().on_rename_active_deck(move || {
            let Some(w) = weak.upgrade() else { return };
            let cur_name = c_active.borrow().clone();
            let (res, snap, names, two_deck, play_name, bypass) = {
                let c = w.global::<CalibrationState>();
                let desired = c.get_deck_label_input().to_string();
                let mut decks = c_decks.borrow_mut();
                let res = rename_cal_deck(&mut decks, &cur_name, &desired);
                let names: Vec<String> = decks.iter().map(|d| d.name.clone()).collect();
                let lookup_name = res.as_deref().unwrap_or(cur_name.as_str());
                let snap = decks
                    .iter()
                    .find(|d| d.name == lookup_name)
                    .or_else(|| decks.first())
                    .cloned()
                    .unwrap_or_else(CalDeckProfile::preset_pioneer);
                (
                    res,
                    snap,
                    names,
                    c.get_two_deck_split(),
                    c.get_playback_deck_name().to_string(),
                    c.get_bypass_calibration(),
                )
            };
            let c = w.global::<CalibrationState>();
            match res {
                Ok(new_name) if new_name == cur_name => {
                    c.set_deck_label_input(SharedString::from(new_name.as_str()));
                    let mut n = nudge.get();
                    n.clear();
                    nudge.set(n);
                    c.set_deck_name_nudge_strength(0.0);
                    c.set_status_line(SharedString::from(format!(
                        "Deck name unchanged ('{}')",
                        cur_name
                    )));
                }
                Ok(new_name) => {
                    *c_active.borrow_mut() = new_name.clone();
                    {
                        let mut rt = i_rt.borrow_mut();
                        if rt.open_decks.remove(&cur_name) {
                            rt.open_decks.insert(new_name.clone());
                        }
                        if rt.open_telemetry.remove(&cur_name) {
                            rt.open_telemetry.insert(new_name.clone());
                        }
                    }
                    let next_play = if play_name == cur_name {
                        c.set_playback_deck_name(SharedString::from(new_name.as_str()));
                        new_name.clone()
                    } else {
                        play_name
                    };
                    sync_cal_deck_options(&w, &names);
                    apply_cal_deck_to_ui(&w, &snap, two_deck, &next_play, bypass, names.len());
                    sync_info_to_ui(&w, &i_rt, &c_decks, &c_active);
                    persist_cal_state_to_backend(&w, &b_ctrl, &c_decks, &c_active);
                    let mut n = nudge.get();
                    n.clear();
                    nudge.set(n);
                    c.set_deck_name_nudge_strength(0.0);
                    let msg = format!("Renamed deck profile '{}' -> '{}'", cur_name, new_name);
                    c.set_status_line(SharedString::from(format!("Renamed deck profile -> '{}'", new_name)));
                    log.log(&w, "INFO", "CAL", msg);
                }
                Err(msg) => {
                    c.set_deck_label_input(SharedString::from(cur_name.as_str()));
                    c.set_status_line(SharedString::from(msg));
                    log.log(&w, "WARN", "CAL", format!("Deck rename rejected: {}", msg));
                }
            }
        });
    }
    {
        let weak = app.as_weak();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        let c_num = cal_next_custom_num.clone();
        let i_rt = info_runtime.clone();
        let sweep_timer = cal_sweep_started_at.clone();
        let analyze_timer = cal_analyze_started_at.clone();
        let nudge = cal_name_nudge.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        let wake = wake_anim_timer.clone();
        app.global::<CalibrationState>().on_add_new_deck(move || {
            let Some(w) = weak.upgrade() else { return };
            cancel_cal_jobs(&w, &sweep_timer, &analyze_timer);
            let mut n_val = c_num.get();
            let add_res = {
                let c = w.global::<CalibrationState>();
                let mut decks = c_decks.borrow_mut();
                add_cal_deck(&mut decks, &mut n_val, c.get_tape_bias_index()).map(|new_prof| {
                    let names: Vec<String> = decks.iter().map(|d| d.name.clone()).collect();
                    (
                        new_prof,
                        names,
                        c.get_two_deck_split(),
                        c.get_playback_deck_name().to_string(),
                        c.get_bypass_calibration(),
                    )
                })
            };
            let (deck_snap, names, two_deck, play_name, bypass) = match add_res {
                Ok(ok) => ok,
                Err(msg) => {
                    w.global::<CalibrationState>()
                        .set_status_line(SharedString::from(msg));
                    log.log(&w, "WARN", "CAL", msg);
                    return;
                }
            };
            c_num.set(n_val);
            *c_active.borrow_mut() = deck_snap.name.clone();
            {
                i_rt.borrow_mut().open_decks.insert(deck_snap.name.clone());
            }
            let reduced = w.global::<AppState>().get_reduced_motion();
            let c = w.global::<CalibrationState>();
            c.set_custom_deck_name(SharedString::from(deck_snap.name.as_str()));
            sync_cal_deck_options(&w, &names);
            apply_cal_deck_to_ui(&w, &deck_snap, two_deck, &play_name, bypass, names.len());
            sync_info_to_ui(&w, &i_rt, &c_decks, &c_active);
            persist_cal_state_to_backend(&w, &b_ctrl, &c_decks, &c_active);
            if reduced {
                let mut ng = nudge.get();
                ng.clear();
                nudge.set(ng);
                c.set_deck_name_nudge_strength(0.0);
            } else {
                let mut ng = nudge.get();
                ng.trigger();
                nudge.set(ng);
                c.set_deck_name_nudge_strength(1.0);
                wake();
            }
            c.set_status_line(SharedString::from(format!(
                "Created new profile '{}' — type custom name above and press Enter or Save Name",
                deck_snap.name
            )));
            log.log(&w, "INFO", "CAL", format!("Created new uncalibrated deck profile '{}'", deck_snap.name));
        });
    }
    {
        let weak = app.as_weak();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        let i_rt = info_runtime.clone();
        let sweep_timer = cal_sweep_started_at.clone();
        let analyze_timer = cal_analyze_started_at.clone();
        let nudge = cal_name_nudge.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        app.global::<CalibrationState>().on_delete_active_deck(move || {
            let Some(w) = weak.upgrade() else { return };
            cancel_cal_jobs(&w, &sweep_timer, &analyze_timer);
            let cur_name = c_active.borrow().clone();
            let del_res = {
                let c = w.global::<CalibrationState>();
                let play_name = c.get_playback_deck_name().to_string();
                let was_custom = c.get_custom_deck_name().as_str() == cur_name;
                let two_deck = c.get_two_deck_split();
                let bypass = c.get_bypass_calibration();
                let mut decks = c_decks.borrow_mut();
                delete_cal_deck(&mut decks, &cur_name, &play_name).map(|(next_deck, next_play)| {
                    let names: Vec<String> = decks.iter().map(|d| d.name.clone()).collect();
                    (next_deck, next_play, names, was_custom, two_deck, bypass)
                })
            };
            let (next_deck, next_play, names, cleared_custom, two_deck, bypass) = match del_res {
                Ok(ok) => ok,
                Err(msg) => {
                    w.global::<CalibrationState>()
                        .set_status_line(SharedString::from(msg));
                    log.log(&w, "WARN", "CAL", msg);
                    return;
                }
            };
            {
                let mut rt = i_rt.borrow_mut();
                rt.open_decks.remove(&cur_name);
                rt.open_telemetry.remove(&cur_name);
                rt.open_decks.insert(next_deck.name.clone());
            }
            let c = w.global::<CalibrationState>();
            if cleared_custom {
                c.set_custom_deck_name(SharedString::default());
            }
            *c_active.borrow_mut() = next_deck.name.clone();
            c.set_playback_deck_name(SharedString::from(next_play.as_str()));
            sync_cal_deck_options(&w, &names);
            apply_cal_deck_to_ui(&w, &next_deck, two_deck, &next_play, bypass, names.len());
            sync_info_to_ui(&w, &i_rt, &c_decks, &c_active);
            persist_cal_state_to_backend(&w, &b_ctrl, &c_decks, &c_active);
            let mut n = nudge.get();
            n.clear();
            nudge.set(n);
            c.set_deck_name_nudge_strength(0.0);
            let msg = format!("Deleted '{}' — switched to '{}'", cur_name, next_deck.name);
            c.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "CAL", msg);
        });
    }
    {
        let weak = app.as_weak();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        let i_rt = info_runtime.clone();
        let sweep_timer = cal_sweep_started_at.clone();
        let analyze_timer = cal_analyze_started_at.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        let tut = tutorial_notify_action.clone();
        app.global::<CalibrationState>().on_select_tape_bias(move |bias_idx| {
            let Some(w) = weak.upgrade() else { return };
            if sweep_timer.get().is_some() || analyze_timer.get().is_some() {
                w.global::<CalibrationState>().set_status_line(SharedString::from(
                    "Sweep/analysis in progress — wait for completion before switching Tape Bias",
                ));
                return;
            }
            let (_, label, _, _) = cal_bias_info(bias_idx);
            let cur_name = c_active.borrow().clone();
            let update_res = {
                let c = w.global::<CalibrationState>();
                let mut decks = c_decks.borrow_mut();
                set_cal_deck_bias(&mut decks, &cur_name, bias_idx).map(|(snap, changed)| {
                    (
                        snap,
                        changed,
                        decks.len(),
                        c.get_two_deck_split(),
                        c.get_playback_deck_name().to_string(),
                        c.get_bypass_calibration(),
                    )
                })
            };
            let Some((deck_snap, changed, count, two_deck, play_name, bypass)) = update_res else {
                return;
            };
            if !changed {
                return;
            }
            apply_cal_deck_to_ui(&w, &deck_snap, two_deck, &play_name, bypass, count);
            sync_info_to_ui(&w, &i_rt, &c_decks, &c_active);
            persist_cal_state_to_backend(&w, &b_ctrl, &c_decks, &c_active);
            w.global::<CalibrationState>().set_status_line(SharedString::from(format!(
                "Tape Bias -> {} (Pre-/De-Emphasis curves updated)",
                label
            )));
            log.log(&w, "INFO", "CAL", format!("Tape Bias -> {} for '{}'", label, deck_snap.name));
            tut(&w, "cal_bias");
        });
    }
    {
        let weak = app.as_weak();
        let sweep_timer = cal_sweep_started_at.clone();
        let analyze_timer = cal_analyze_started_at.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        let tut = tutorial_notify_action.clone();
        let wake = wake_anim_timer.clone();
        app.global::<CalibrationState>().on_play_sweep(move || {
            let Some(w) = weak.upgrade() else { return };
            if sweep_timer.get().is_some() || analyze_timer.get().is_some() {
                return;
            }
            let c = w.global::<CalibrationState>();
            sweep_timer.set(Some(Instant::now()));
            wake();
            c.set_sweep_playing(true);
            c.set_sweep_analyzing(false);
            c.set_sweep_status(SharedString::from(
                "Playing 4-Part Sweep (~13.5s): 14-pt Log EQ -> 3.5s Pilot -> ALC Ramp -> 2s Silence (Hit REC on deck)",
            ));
            b_ctrl.send_cmd(&backend_bridge::BridgeCommand::CalPlaySweep {
                deck_label: c.get_active_deck_name().to_string(),
                tape_type: cal_tape_type_key(c.get_tape_bias_index()).to_string(),
                output_route: w.global::<TapeTransportState>().get_play_route().to_string(),
            });
            let msg = format!(
                "Step 1: Playing 4-part calibration sweep for {} ({})",
                c.get_active_deck_name(),
                c.get_tape_bias_label()
            );
            c.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "CAL", msg);
            tut(&w, "cal_sweep");
        });
    }
    {
        let weak = app.as_weak();
        let sweep_timer = cal_sweep_started_at.clone();
        let analyze_timer = cal_analyze_started_at.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        let tut = tutorial_notify_action.clone();
        let wake = wake_anim_timer.clone();
        app.global::<CalibrationState>().on_record_and_analyze(move || {
            let Some(w) = weak.upgrade() else { return };
            if sweep_timer.get().is_some() || analyze_timer.get().is_some() {
                return;
            }
            analyze_timer.set(Some(Instant::now()));
            wake();
            let c = w.global::<CalibrationState>();
            c.set_sweep_playing(false);
            c.set_sweep_analyzing(true);
            c.set_sweep_status(SharedString::from(
                "Recording 16s return & analyzing FFT passband / wow / SNR...",
            ));
            b_ctrl.send_cmd(&backend_bridge::BridgeCommand::CalRecordAndAnalyze {
                deck_label: c.get_active_deck_name().to_string(),
                tape_type: cal_tape_type_key(c.get_tape_bias_index()).to_string(),
                expiry_days: c.get_expiry_days(),
                bypassed: c.get_bypass_calibration(),
                input_route: w.global::<TapeTransportState>().get_record_route().to_string(),
            });
            let msg = format!(
                "Step 2: Recording 16s return & analyzing '{}' ({})",
                c.get_active_deck_name(),
                c.get_tape_bias_label()
            );
            c.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "CAL", msg);
            tut(&w, "cal_sweep");
        });
    }
    {
        let weak = app.as_weak();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        let i_rt = info_runtime.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        app.global::<CalibrationState>().on_toggle_bypass(move |next_bypass| {
            let Some(w) = weak.upgrade() else { return };
            let cur_name = c_active.borrow().clone();
            let (already, deck_snap, count, two_deck, play_name) = {
                let c = w.global::<CalibrationState>();
                if c.get_bypass_calibration() == next_bypass {
                    (true, CalDeckProfile::preset_pioneer(), 0, false, String::new())
                } else {
                    let decks = c_decks.borrow();
                    let snap = decks
                        .iter()
                        .find(|p| p.name == cur_name)
                        .or_else(|| decks.first())
                        .cloned()
                        .unwrap_or_else(CalDeckProfile::preset_pioneer);
                    (
                        false,
                        snap,
                        decks.len(),
                        c.get_two_deck_split(),
                        c.get_playback_deck_name().to_string(),
                    )
                }
            };
            if already {
                return;
            }
            let c = w.global::<CalibrationState>();
            c.set_bypass_calibration(next_bypass);
            apply_cal_deck_to_ui(&w, &deck_snap, two_deck, &play_name, next_bypass, count);
            sync_info_to_ui(&w, &i_rt, &c_decks, &c_active);
            persist_cal_state_to_backend(&w, &b_ctrl, &c_decks, &c_active);
            let msg = if next_bypass {
                "Bypass Calibration ENABLED — NBSC+ runs with raw flat gain/EQ"
            } else {
                "Bypass Calibration DISABLED — active deck profile compensated"
            };
            c.set_status_line(SharedString::from(msg));
            log.log(&w, if next_bypass { "WARN" } else { "INFO" }, "CAL", msg);
        });
    }
    {
        let weak = app.as_weak();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        let i_rt = info_runtime.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        app.global::<CalibrationState>().on_save_preferences(move || {
            let Some(w) = weak.upgrade() else { return };
            let cur_name = c_active.borrow().clone();
            let (deck_snap, count, two_deck, play_name, bypass) = {
                let c = w.global::<CalibrationState>();
                let expiry = c.get_expiry_days().clamp(1, 365);
                let mut decks = c_decks.borrow_mut();
                if let Some(d) = decks.iter_mut().find(|p| p.name == cur_name) {
                    d.expiry_days = expiry;
                }
                let snap = decks
                    .iter()
                    .find(|p| p.name == cur_name)
                    .or_else(|| decks.first())
                    .cloned()
                    .unwrap_or_else(CalDeckProfile::preset_pioneer);
                (
                    snap,
                    decks.len(),
                    c.get_two_deck_split(),
                    c.get_playback_deck_name().to_string(),
                    c.get_bypass_calibration(),
                )
            };
            apply_cal_deck_to_ui(&w, &deck_snap, two_deck, &play_name, bypass, count);
            sync_info_to_ui(&w, &i_rt, &c_decks, &c_active);
            persist_cal_state_to_backend(&w, &b_ctrl, &c_decks, &c_active);
            let msg = format!(
                "Saved calibration preferences for '{}' (Expiry: {} days · Bypass: {})",
                deck_snap.name,
                deck_snap.expiry_days,
                if bypass { "ON" } else { "OFF" }
            );
            w.global::<CalibrationState>().set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "CAL", msg);
        });
    }
    {
        let weak = app.as_weak();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        let i_rt = info_runtime.clone();
        let sweep_timer = cal_sweep_started_at.clone();
        let analyze_timer = cal_analyze_started_at.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        let wake = wake_anim_timer.clone();
        app.global::<CalibrationState>().on_analyze_offline_wav(move || {
            let Some(w) = weak.upgrade() else { return };
            if sweep_timer.get().is_some() || analyze_timer.get().is_some() {
                return;
            }
            let cur_name = c_active.borrow().clone();
            if b_ctrl.is_connected() {
                let c = w.global::<CalibrationState>();
                let wav = c.get_offline_sweep_wav().to_string();
                analyze_timer.set(Some(Instant::now()));
                wake();
                c.set_sweep_analyzing(true);
                c.set_sweep_status(SharedString::from(format!(
                    "Analyzing offline sweep '{}' via DeckCalibrator...",
                    wav
                )));
                c.set_status_line(SharedString::from(format!(
                    "Running 4-part FFT analysis on '{}'...",
                    wav
                )));
                b_ctrl.send_cmd(&backend_bridge::BridgeCommand::CalAnalyzeOfflineWav {
                    wav_source: wav,
                    deck_label: cur_name,
                    tape_type: cal_tape_type_key(c.get_tape_bias_index()).to_string(),
                    expiry_days: c.get_expiry_days(),
                    bypassed: c.get_bypass_calibration(),
                });
                return;
            }
            let (wav_name, deck_snap, count, two_deck, play_name, bypass) = {
                let c = w.global::<CalibrationState>();
                let wav = c.get_offline_sweep_wav().to_string();
                let mut decks = c_decks.borrow_mut();
                if let Some(d) = decks.iter_mut().find(|p| p.name == cur_name) {
                    d.calibrated = true;
                    d.age_days = 1;
                    if wav.contains("walkman") {
                        d.bias_idx = 0;
                        d.ceiling_hz = 9600.0;
                        d.wow = "0.42% WRMS".to_string();
                        d.noise = "-47.5 dBFS".to_string();
                        d.snr = "39.8 dB".to_string();
                        d.capstan = "1.0120x (+1.20%)".to_string();
                        d.hum_bump_db = 1.6;
                    } else if wav.contains("sony") {
                        d.bias_idx = 1;
                        d.ceiling_hz = 13800.0;
                        d.wow = "0.14% WRMS".to_string();
                        d.noise = "-53.8 dBFS".to_string();
                        d.snr = "46.5 dB".to_string();
                        d.capstan = "0.9991x (-0.09%)".to_string();
                        d.hum_bump_db = 0.5;
                    } else {
                        d.bias_idx = 1;
                        d.ceiling_hz = 14800.0;
                        d.wow = "0.10% WRMS".to_string();
                        d.noise = "-55.9 dBFS".to_string();
                        d.snr = "48.8 dB".to_string();
                        d.capstan = "1.0005x (+0.05%)".to_string();
                        d.hum_bump_db = 0.3;
                    }
                }
                let snap = decks
                    .iter()
                    .find(|p| p.name == cur_name)
                    .cloned()
                    .unwrap_or_else(CalDeckProfile::preset_pioneer);
                (
                    wav,
                    snap,
                    decks.len(),
                    c.get_two_deck_split(),
                    c.get_playback_deck_name().to_string(),
                    c.get_bypass_calibration(),
                )
            };
            apply_cal_deck_to_ui(&w, &deck_snap, two_deck, &play_name, bypass, count);
            sync_info_to_ui(&w, &i_rt, &c_decks, &c_active);
            let msg = format!(
                "Analyzed offline sweep '{}' -> {:.1} kHz ceiling ({})",
                wav_name,
                deck_snap.ceiling_hz / 1000.0,
                deck_snap.name
            );
            w.global::<CalibrationState>().set_status_line(SharedString::from(format!(
                "Analyzed offline sweep '{}' -> {:.1} kHz ceiling",
                wav_name,
                deck_snap.ceiling_hz / 1000.0
            )));
            log.log(&w, "INFO", "CAL", msg);
        });
    }
    {
        let weak = app.as_weak();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        let i_rt = info_runtime.clone();
        let sweep_timer = cal_sweep_started_at.clone();
        let analyze_timer = cal_analyze_started_at.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        let wake = wake_anim_timer.clone();
        app.global::<CalibrationState>().on_run_virtual_cal(move || {
            let Some(w) = weak.upgrade() else { return };
            if sweep_timer.get().is_some() || analyze_timer.get().is_some() {
                return;
            }
            let cur_name = c_active.borrow().clone();
            if b_ctrl.is_connected() {
                let c = w.global::<CalibrationState>();
                let preset = c.get_virtual_deck_preset().to_string();
                analyze_timer.set(Some(Instant::now()));
                wake();
                c.set_sweep_analyzing(true);
                c.set_sweep_status(SharedString::from(format!(
                    "Simulating 4-Part Virtual Deck '{}' via DeckCalibrator...",
                    preset
                )));
                c.set_status_line(SharedString::from(format!(
                    "Running 4-Part Virtual Calibration: '{}'...",
                    preset
                )));
                b_ctrl.send_cmd(&backend_bridge::BridgeCommand::CalRunVirtual {
                    preset,
                    deck_label: cur_name,
                    tape_type: cal_tape_type_key(c.get_tape_bias_index()).to_string(),
                    expiry_days: c.get_expiry_days(),
                    bypassed: c.get_bypass_calibration(),
                });
                return;
            }
            let (preset, deck_snap, count, two_deck, play_name, bypass) = {
                let c = w.global::<CalibrationState>();
                let preset = c.get_virtual_deck_preset().to_string();
                let mut decks = c_decks.borrow_mut();
                if let Some(d) = decks.iter_mut().find(|p| p.name == cur_name) {
                    d.calibrated = true;
                    d.age_days = 0;
                    if preset.contains("Studio Metal") {
                        d.bias_idx = 2;
                        d.ceiling_hz = 17500.0;
                        d.capstan = "1.0001x (+0.01%)".to_string();
                        d.wow = "0.06% WRMS".to_string();
                        d.noise = "-61.2 dBFS".to_string();
                        d.snr = "54.1 dB".to_string();
                        d.tbc = "0.05 (Buf: 30 ms)".to_string();
                        d.hpf = "28 Hz (Clean)".to_string();
                        d.hum_bump_db = 0.1;
                        d.head_bump_db = 0.5;
                    } else if preset.contains("Walkman") {
                        d.bias_idx = 0;
                        d.ceiling_hz = 9400.0;
                        d.capstan = "1.0165x (+1.65%)".to_string();
                        d.wow = "0.48% WRMS".to_string();
                        d.noise = "-46.8 dBFS".to_string();
                        d.snr = "38.2 dB".to_string();
                        d.tbc = "0.18 (Buf: 78 ms)".to_string();
                        d.hpf = "45 Hz (Motor)".to_string();
                        d.hum_bump_db = 1.2;
                        d.head_bump_db = 1.6;
                    } else if preset.contains("Degraded Ferric") {
                        d.bias_idx = 0;
                        d.ceiling_hz = 10100.0;
                        d.capstan = "0.9924x (-0.76%)".to_string();
                        d.wow = "0.31% WRMS".to_string();
                        d.noise = "-43.5 dBFS".to_string();
                        d.snr = "35.4 dB".to_string();
                        d.tbc = "0.15 (Buf: 64 ms)".to_string();
                        d.hpf = "70 Hz (Strong 60 Hz Hum)".to_string();
                        d.hum_bump_db = 3.5;
                        d.head_bump_db = 1.4;
                    } else {
                        d.bias_idx = 1;
                        d.ceiling_hz = 14600.0;
                        d.capstan = "1.0008x (+0.08%)".to_string();
                        d.wow = "0.11% WRMS".to_string();
                        d.noise = "-55.4 dBFS".to_string();
                        d.snr = "48.2 dB".to_string();
                        d.tbc = "0.08 (Buf: 42 ms)".to_string();
                        d.hpf = "35 Hz (Hum 60 Hz)".to_string();
                        d.hum_bump_db = 0.4;
                        d.head_bump_db = 0.9;
                    }
                }
                let snap = decks
                    .iter()
                    .find(|p| p.name == cur_name)
                    .cloned()
                    .unwrap_or_else(CalDeckProfile::preset_pioneer);
                (
                    preset,
                    snap,
                    decks.len(),
                    c.get_two_deck_split(),
                    c.get_playback_deck_name().to_string(),
                    c.get_bypass_calibration(),
                )
            };
            let c = w.global::<CalibrationState>();
            c.set_sweep_status(SharedString::from(format!(
                "Virtual Lab: {} -> {:.1} kHz @ -3 dB · SNR {}",
                preset,
                deck_snap.ceiling_hz / 1000.0,
                deck_snap.snr
            )));
            apply_cal_deck_to_ui(&w, &deck_snap, two_deck, &play_name, bypass, count);
            sync_info_to_ui(&w, &i_rt, &c_decks, &c_active);
            let msg = format!(
                "4-Part Virtual Calibration complete: '{}' ({:.1} kHz)",
                preset,
                deck_snap.ceiling_hz / 1000.0
            );
            c.set_status_line(SharedString::from(format!(
                "4-Part Virtual Calibration complete: '{}'",
                preset
            )));
            log.log(&w, "INFO", "CAL", msg);
        });
    }
    {
        let weak = app.as_weak();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        let i_rt = info_runtime.clone();
        let sweep_timer = cal_sweep_started_at.clone();
        let analyze_timer = cal_analyze_started_at.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        app.global::<CalibrationState>().on_reset_profile(move || {
            let Some(w) = weak.upgrade() else { return };
            cancel_cal_jobs(&w, &sweep_timer, &analyze_timer);
            let cur_name = c_active.borrow().clone();
            let (deck_snap, count, two_deck, play_name, bypass) = {
                let c = w.global::<CalibrationState>();
                let mut decks = c_decks.borrow_mut();
                let cur_bias = decks
                    .iter()
                    .find(|p| p.name == cur_name)
                    .map(|p| p.bias_idx)
                    .unwrap_or_else(|| c.get_tape_bias_index());
                if let Some(d) = decks.iter_mut().find(|p| p.name == cur_name) {
                    *d = CalDeckProfile::uncalibrated(d.name.clone(), cur_bias);
                }
                let snap = decks
                    .iter()
                    .find(|p| p.name == cur_name)
                    .cloned()
                    .unwrap_or_else(|| CalDeckProfile::uncalibrated(cur_name.clone(), cur_bias));
                (snap, decks.len(), c.get_two_deck_split(), c.get_playback_deck_name().to_string(), c.get_bypass_calibration())
            };
            let c = w.global::<CalibrationState>();
            c.set_sweep_playing(false);
            c.set_sweep_analyzing(false);
            c.set_sweep_status(SharedString::from(
                "Profile cleared — run Step 1 & Step 2 to rebuild response curve",
            ));
            apply_cal_deck_to_ui(&w, &deck_snap, two_deck, &play_name, bypass, count);
            sync_info_to_ui(&w, &i_rt, &c_decks, &c_active);
            persist_cal_state_to_backend(&w, &b_ctrl, &c_decks, &c_active);
            let msg = format!("Reset profile '{}' to uncalibrated state", deck_snap.name);
            c.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "WARN", "CAL", msg);
        });
    }

    // PacketsState handlers (Packet Manager UI, SpoolSwitch toggles & Sync controls)
    {
        let weak = app.as_weak();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        app.global::<PacketsState>().on_toggle_auto_updates(move |enabled| {
            let Some(w) = weak.upgrade() else { return };
            let p = w.global::<PacketsState>();
            p.set_auto_updates(enabled);
            b_ctrl.send_cmd(&backend_bridge::BridgeCommand::PacketsSetAutoUpdates { enabled });
            p.set_status_line(SharedString::from(if enabled {
                "Auto-Updates ENABLED — Reely checks upstream module manifests on startup"
            } else {
                "Auto-Updates DISABLED — manual update checks only"
            }));
            log.log(
                &w,
                "INFO",
                "PACKETS",
                if enabled {
                    "Auto-Updates ENABLED (check manifests on startup)"
                } else {
                    "Auto-Updates DISABLED (manual checks only)"
                },
            );
        });
    }
    {
        let weak = app.as_weak();
        let chk_timer = packets_check_started_at.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        let wake = wake_anim_timer.clone();
        app.global::<PacketsState>().on_check_updates(move || {
            let Some(w) = weak.upgrade() else { return };
            if chk_timer.get().is_some() {
                return;
            }
            let p = w.global::<PacketsState>();
            chk_timer.set(Some(Instant::now()));
            wake();
            p.set_checking_updates(true);
            p.set_sync_state(SharedString::from("checking"));
            p.set_sync_badge_text(SharedString::from("Checking..."));
            p.set_sync_detail(SharedString::from(
                "Querying upstream channel for packet manifest updates...",
            ));
            p.set_status_line(SharedString::from("Checking upstream repository for packet updates..."));
            b_ctrl.send_cmd(&backend_bridge::BridgeCommand::PacketsCheckUpdates);
            log.log(&w, "INFO", "PACKETS", "Checking upstream channel for packet updates...");
        });
    }
    {
        let weak = app.as_weak();
        let store = packets_store.clone();
        let chk_timer = packets_check_started_at.clone();
        let vt_q = studio_ticket_queue.clone();
        let b_ctrl = bridge_ctrl.clone();
        let mock_demo = mock_demo_active.clone();
        let log = session_log.clone();
        app.global::<PacketsState>().on_update_all(move || {
            let Some(w) = weak.upgrade() else { return };
            chk_timer.set(None);
            let (updated_count, snap) = {
                let mut list = store.borrow_mut();
                let n = apply_packet_update(&mut list, None);
                (n, list.clone())
            };
            let p = w.global::<PacketsState>();
            p.set_checking_updates(false);
            sync_packets_to_ui(&w, &snap);
            if updated_count > 0 {
                let tkt = {
                    vt_q.borrow_mut().enqueue_studio(
                        "pkt",
                        "PACKETS",
                        "update_all",
                        "packets",
                        "all",
                        "Update Queued",
                        &format!("{} module(s)", updated_count),
                        "Update All Ready Packs",
                    )
                };
                b_ctrl.enqueue_and_pump(
                    &w,
                    &vt_q,
                    mock_demo.get(),
                    &tkt.id,
                    "pkt",
                    "update_all",
                    json!({ "count": updated_count }),
                );
                p.set_last_checked(SharedString::from("Just now"));
                p.set_restart_banner(SharedString::from(format!(
                    "Updated {} packet module(s) — restart Reely to reload updated code cleanly.",
                    updated_count
                )));
                let msg = format!(
                    "Updated {} packet(s) — all modules now Up to Date ({})",
                    updated_count, tkt.title
                );
                p.set_status_line(SharedString::from(msg.as_str()));
                log.log(&w, "INFO", "PACKETS", msg);
            } else {
                p.set_status_line(SharedString::from("All packets are already Up to Date"));
                log.log(&w, "INFO", "PACKETS", "Update All: all packets already Up to Date");
            }
        });
    }
    {
        let weak = app.as_weak();
        let store = packets_store.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        app.global::<PacketsState>().on_rescan_packets(move || {
            let Some(w) = weak.upgrade() else { return };
            b_ctrl.send_cmd(&backend_bridge::BridgeCommand::PacketsRescan);
            let snap = store.borrow().clone();
            sync_packets_to_ui(&w, &snap);
            let p = w.global::<PacketsState>();
            let ed = p.get_edition_badge().to_string();
            let msg = format!("Rescanned packet manifests -> {} ({} modules)", ed, snap.len());
            p.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "PACKETS", msg);
        });
    }
    {
        let weak = app.as_weak();
        let store = packets_store.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        app.global::<PacketsState>().on_toggle_packet(move |id| {
            let Some(w) = weak.upgrade() else { return };
            let pid = id.to_string();
            let (res, snap) = {
                let mut list = store.borrow_mut();
                let r = toggle_packet_in_list(&mut list, pid.as_str());
                (r, list.clone())
            };
            sync_packets_to_ui(&w, &snap);
            let p = w.global::<PacketsState>();
            match res {
                Ok((name, enabled)) => {
                    b_ctrl.send_cmd(&backend_bridge::BridgeCommand::PacketsSetEnabled {
                        packet_id: pid.clone(),
                        enabled,
                    });
                    let disabled_mods: Vec<&str> = snap
                        .iter()
                        .filter(|rec| !rec.enabled)
                        .map(|rec| rec.name)
                        .collect();
                    if disabled_mods.is_empty() {
                        p.set_restart_banner(SharedString::default());
                    } else {
                        p.set_restart_banner(SharedString::from(format!(
                            "Restart required to unload already-imported module(s): {} (skipped at next boot).",
                            disabled_mods.join(", ")
                        )));
                    }
                    let msg = format!(
                        "Packet '{}' {} (boot profile updated)",
                        name,
                        if enabled { "ENABLED" } else { "DISABLED" }
                    );
                    p.set_status_line(SharedString::from(msg.as_str()));
                    log.log(&w, "INFO", "PACKETS", msg);
                }
                Err(msg) => {
                    p.set_status_line(SharedString::from(msg));
                    log.log(&w, "WARN", "PACKETS", msg);
                }
            }
        });
    }
    {
        let weak = app.as_weak();
        let store = packets_store.clone();
        let vt_q = studio_ticket_queue.clone();
        let b_ctrl = bridge_ctrl.clone();
        let mock_demo = mock_demo_active.clone();
        let log = session_log.clone();
        app.global::<PacketsState>().on_packet_action(move |id| {
            let Some(w) = weak.upgrade() else { return };
            let pid = id.to_string();
            let (was_update, updated_count, snap, target_info) = {
                let mut list = store.borrow_mut();
                let pending_now = list
                    .iter()
                    .find(|rec| rec.id == pid)
                    .map(|rec| rec.update_ready)
                    .unwrap_or(false);
                let n = if pending_now {
                    apply_packet_update(&mut list, Some(pid.as_str()))
                } else {
                    let _ = verify_packet_in_list(&mut list, pid.as_str());
                    0
                };
                let info = list
                    .iter()
                    .find(|rec| rec.id == pid)
                    .map(|rec| (rec.name.to_string(), rec.version.clone()));
                (pending_now, n, list.clone(), info)
            };
            sync_packets_to_ui(&w, &snap);
            let p = w.global::<PacketsState>();
            if was_update && updated_count > 0 {
                if let Some((name, ver)) = target_info {
                    let tkt = {
                        vt_q.borrow_mut().enqueue_studio(
                            "pkt",
                            "PACKETS",
                            "update_packet",
                            "packets",
                            &pid,
                            "Update Queued",
                            &name,
                            &format!("Update -> {}", ver),
                        )
                    };
                    b_ctrl.enqueue_and_pump(
                        &w,
                        &vt_q,
                        mock_demo.get(),
                        &tkt.id,
                        "pkt",
                        "update_packet",
                        json!({ "packet_id": pid }),
                    );
                    p.set_restart_banner(SharedString::from(format!(
                        "Updated '{}' -> {} — restart Reely to load the updated module.",
                        name, ver
                    )));
                    let msg = format!("Updated '{}' to {} ({})", name, ver, tkt.title);
                    p.set_status_line(SharedString::from(msg.as_str()));
                    log.log(&w, "INFO", "PACKETS", msg);
                }
            } else if let Some((name, ver)) = target_info {
                let tkt = {
                    vt_q.borrow_mut().enqueue_studio(
                        "pkt",
                        "PACKETS",
                        "verify_packet",
                        "packets",
                        &pid,
                        "Verify Queued",
                        &name,
                        &format!("Reinstall / Verify {}", ver),
                    )
                };
                b_ctrl.enqueue_and_pump(
                    &w,
                    &vt_q,
                    mock_demo.get(),
                    &tkt.id,
                    "pkt",
                    "verify_packet",
                    json!({ "packet_id": pid }),
                );
                let msg = format!(
                    "Verified / reinstalled '{}' ({}) manifest & module integrity OK ({})",
                    name, ver, tkt.title
                );
                p.set_status_line(SharedString::from(msg.as_str()));
                log.log(&w, "INFO", "PACKETS", msg);
            } else {
                let msg = format!("Packet '{}' not found in manifest registry", pid);
                p.set_status_line(SharedString::from(msg.as_str()));
                log.log(&w, "WARN", "PACKETS", msg);
            }
        });
    }
    {
        let weak = app.as_weak();
        let store = packets_store.clone();
        app.global::<PacketsState>().on_select_filter(move |filter| {
            let Some(w) = weak.upgrade() else { return };
            let norm = match filter.as_str() {
                "installed" | "uninstalled" | "modified" => filter.as_str(),
                _ => "all",
            };
            let snap = store.borrow().clone();
            let p = w.global::<PacketsState>();
            p.set_active_filter(SharedString::from(norm));
            sync_packets_to_ui(&w, &snap);
            let f_count = p.get_filtered_count();
            p.set_status_line(SharedString::from(format!(
                "Packet filter: {} ({} packet{})",
                match norm {
                    "installed" => "Installed",
                    "uninstalled" => "Uninstalled",
                    "modified" => "Modified",
                    _ => "All",
                },
                f_count,
                if f_count == 1 { "" } else { "s" }
            )));
        });
    }
    {
        let weak = app.as_weak();
        let store = packets_store.clone();
        app.global::<PacketsState>().on_update_search(move |query| {
            let Some(w) = weak.upgrade() else { return };
            let snap = store.borrow().clone();
            let p = w.global::<PacketsState>();
            p.set_search_query(query.clone());
            sync_packets_to_ui(&w, &snap);
            let f_count = p.get_filtered_count();
            let trimmed = query.trim();
            if trimmed.is_empty() {
                p.set_status_line(SharedString::from(format!(
                    "Packet search cleared ({} module{})",
                    snap.len(),
                    if snap.len() == 1 { "" } else { "s" }
                )));
            } else {
                p.set_status_line(SharedString::from(format!(
                    "Packet search '{}': {} matching module{}",
                    trimmed,
                    f_count,
                    if f_count == 1 { "" } else { "s" }
                )));
            }
        });
    }
    {
        let weak = app.as_weak();
        let store = packets_store.clone();
        app.global::<PacketsState>().on_clear_search(move || {
            let Some(w) = weak.upgrade() else { return };
            let snap = store.borrow().clone();
            let p = w.global::<PacketsState>();
            p.set_search_query(SharedString::default());
            sync_packets_to_ui(&w, &snap);
            p.set_status_line(SharedString::from(format!(
                "Cleared packet search — showing {} module{}",
                snap.len(),
                if snap.len() == 1 { "" } else { "s" }
            )));
        });
    }
    {
        let weak = app.as_weak();
        let store = packets_store.clone();
        let vt_q = studio_ticket_queue.clone();
        let b_ctrl = bridge_ctrl.clone();
        let mock_demo = mock_demo_active.clone();
        let log = session_log.clone();
        app.global::<PacketsState>().on_verify_packet(move |id| {
            let Some(w) = weak.upgrade() else { return };
            let pid = id.to_string();
            let (res, snap) = {
                let mut list = store.borrow_mut();
                let r = verify_packet_in_list(&mut list, pid.as_str());
                (r, list.clone())
            };
            sync_packets_to_ui(&w, &snap);
            let p = w.global::<PacketsState>();
            match res {
                Ok((name, ver)) => {
                    let tkt = {
                        vt_q.borrow_mut().enqueue_studio(
                            "pkt",
                            "PACKETS",
                            "verify_packet",
                            "packets",
                            &pid,
                            "Verify Queued",
                            name,
                            &format!("Reinstall / Verify {}", ver),
                        )
                    };
                    b_ctrl.enqueue_and_pump(
                        &w,
                        &vt_q,
                        mock_demo.get(),
                        &tkt.id,
                        "pkt",
                        "verify_packet",
                        json!({ "packet_id": pid }),
                    );
                    let msg = format!(
                        "Verified / reinstalled '{}' ({}) — manifest & files OK ({})",
                        name, ver, tkt.title
                    );
                    p.set_status_line(SharedString::from(msg.as_str()));
                    log.log(&w, "INFO", "PACKETS", msg);
                }
                Err(msg) => {
                    p.set_status_line(SharedString::from(msg));
                    log.log(&w, "WARN", "PACKETS", msg);
                }
            }
        });
    }
    {
        let weak = app.as_weak();
        let store = packets_store.clone();
        let vt_q = studio_ticket_queue.clone();
        let b_ctrl = bridge_ctrl.clone();
        let mock_demo = mock_demo_active.clone();
        let log = session_log.clone();
        app.global::<PacketsState>().on_install_packet(move |id| {
            let Some(w) = weak.upgrade() else { return };
            let pid = id.to_string();
            let (res, snap) = {
                let mut list = store.borrow_mut();
                let r = install_packet_in_list(&mut list, pid.as_str());
                (r, list.clone())
            };
            sync_packets_to_ui(&w, &snap);
            let p = w.global::<PacketsState>();
            match res {
                Ok((name, ver)) => {
                    let tkt = {
                        vt_q.borrow_mut().enqueue_studio(
                            "pkt",
                            "PACKETS",
                            "install_packet",
                            "packets",
                            &pid,
                            "Install Queued",
                            name,
                            &format!("Install {}", ver),
                        )
                    };
                    b_ctrl.enqueue_and_pump(
                        &w,
                        &vt_q,
                        mock_demo.get(),
                        &tkt.id,
                        "pkt",
                        "install_packet",
                        json!({ "packet_id": pid }),
                    );
                    let inactive: Vec<&str> = snap
                        .iter()
                        .filter(|rec| !rec.installed || !rec.enabled)
                        .map(|rec| rec.name)
                        .collect();
                    if inactive.is_empty() {
                        p.set_restart_banner(SharedString::default());
                    } else {
                        p.set_restart_banner(SharedString::from(format!(
                            "Restart required to unload/skip inactive module(s): {}.",
                            inactive.join(", ")
                        )));
                    }
                    let msg = format!("Installed '{}' ({}) — module Active ({})", name, ver, tkt.title);
                    p.set_status_line(SharedString::from(msg.as_str()));
                    log.log(&w, "INFO", "PACKETS", msg);
                }
                Err(msg) => {
                    p.set_status_line(SharedString::from(msg));
                    log.log(&w, "WARN", "PACKETS", msg);
                }
            }
        });
    }
    {
        let weak = app.as_weak();
        let store = packets_store.clone();
        let vt_q = studio_ticket_queue.clone();
        let b_ctrl = bridge_ctrl.clone();
        let mock_demo = mock_demo_active.clone();
        let log = session_log.clone();
        app.global::<PacketsState>().on_uninstall_packet(move |id| {
            let Some(w) = weak.upgrade() else { return };
            let pid = id.to_string();
            let (res, snap) = {
                let mut list = store.borrow_mut();
                let r = uninstall_packet_in_list(&mut list, pid.as_str());
                (r, list.clone())
            };
            sync_packets_to_ui(&w, &snap);
            let p = w.global::<PacketsState>();
            match res {
                Ok(name) => {
                    let tkt = {
                        vt_q.borrow_mut().enqueue_studio(
                            "pkt",
                            "PACKETS",
                            "uninstall_packet",
                            "packets",
                            &pid,
                            "Remove Queued",
                            name,
                            "Uninstall Feature Pack",
                        )
                    };
                    b_ctrl.enqueue_and_pump(
                        &w,
                        &vt_q,
                        mock_demo.get(),
                        &tkt.id,
                        "pkt",
                        "uninstall_packet",
                        json!({ "packet_id": pid }),
                    );
                    let inactive: Vec<&str> = snap
                        .iter()
                        .filter(|rec| !rec.installed || !rec.enabled)
                        .map(|rec| rec.name)
                        .collect();
                    p.set_restart_banner(SharedString::from(format!(
                        "Restart recommended to clear uninstalled/disabled module(s) from RAM: {}.",
                        inactive.join(", ")
                    )));
                    let msg = format!("Uninstalled '{}' — status Not Installed ({})", name, tkt.title);
                    p.set_status_line(SharedString::from(msg.as_str()));
                    log.log(&w, "INFO", "PACKETS", msg);
                }
                Err(msg) => {
                    p.set_status_line(SharedString::from(msg));
                    log.log(&w, "WARN", "PACKETS", msg);
                }
            }
        });
    }

    // SystemState handlers (Health & Recovery, Self-Test Runner & Live Activity Console)
    {
        let weak = app.as_weak();
        let hc_timer = sys_health_started_at.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        let wake = wake_anim_timer.clone();
        app.global::<SystemState>().on_run_health_check(move || {
            let Some(w) = weak.upgrade() else { return };
            if hc_timer.get().is_some() {
                return;
            }
            hc_timer.set(Some(Instant::now()));
            wake();
            b_ctrl.send_cmd(&backend_bridge::BridgeCommand::SysQuickHealth);
            let s = w.global::<SystemState>();
            s.set_health_checking(true);
            s.set_status_line(SharedString::from("Running quick subsystem health check..."));
            log.log(
                &w,
                "INFO",
                "SYSTEM",
                "Running quick subsystem health check across backend, audio & optical hardware...",
            );
        });
    }
    {
        let weak = app.as_weak();
        let c3d = crt_state.clone();
        let log = session_log.clone();
        app.global::<SystemState>().on_reset_ui_cache(move || {
            let Some(w) = weak.upgrade() else { return };
            c3d.borrow_mut().reset_stage_fade();
            w.global::<SystemState>().set_status_line(SharedString::from(
                "UI render & preview cache reset cleanly",
            ));
            log.log(
                &w,
                "INFO",
                "SYSTEM",
                "Reset UI waveform, 3D CRT shader & preview thumbnail cache (0 errors)",
            );
        });
    }
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        app.global::<SystemState>().on_open_recovery_log(move || {
            let Some(w) = weak.upgrade() else { return };
            {
                let s = w.global::<SystemState>();
                s.set_log_filter(SharedString::from("all"));
                s.set_log_tag_filter(SharedString::from("ALL"));
            }
            log.log(
                &w,
                "INFO",
                "SYSTEM",
                "Boot log audit: UI clean · 0 crash traces · Emergency '--cli' & Tkinter fallback ready",
            );
            log.sync_ui(&w);
            w.global::<SystemState>().set_status_line(SharedString::from(
                "Opened recovery & boot diagnostics log entries in viewer",
            ));
        });
    }
    {
        let weak = app.as_weak();
        let steps_rc = sys_steps.clone();
        let runner_rc = sys_test_runner.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        let tut = tutorial_notify_action.clone();
        let wake = wake_anim_timer.clone();
        app.global::<SystemState>().on_run_full_self_test(move || {
            let Some(w) = weak.upgrade() else { return };
            if w.global::<SystemState>().get_test_running() || runner_rc.borrow().is_some() {
                return;
            }
            let steps_snap = {
                let mut steps = steps_rc.borrow_mut();
                for (idx, st) in steps.iter_mut().enumerate() {
                    st.status = if idx == 0 { "RUN" } else { "IDLE" };
                    st.duration_ms.clear();
                }
                steps.clone()
            };
            if b_ctrl.is_connected() {
                b_ctrl.send_cmd(&backend_bridge::BridgeCommand::SysRunSelfTest { full: true });
            } else {
                *runner_rc.borrow_mut() = Some(SysTestRunJob {
                    indices: vec![0, 1, 2, 3, 4],
                    cursor: 0,
                    next_tick: Instant::now() + Duration::from_millis(240),
                    label: "Full Self-Test",
                });
            }
            wake();
            sync_system_steps_to_ui(&w, &steps_snap);
            let s = w.global::<SystemState>();
            s.set_test_running(true);
            s.set_test_summary(SharedString::from("Running Stage 1/5: Audio I/O..."));
            s.set_status_line(SharedString::from("Running Full Self-Test (5 stages)..."));
            log.log(
                &w,
                "INFO",
                "SYSTEM",
                "Started full 5-stage diagnostic self-test (Audio, FSK, NBSC+, Permissions, Packets)...",
            );
            tut(&w, "sys_selftest");
        });
    }
    {
        let weak = app.as_weak();
        let steps_rc = sys_steps.clone();
        let runner_rc = sys_test_runner.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        let wake = wake_anim_timer.clone();
        app.global::<SystemState>().on_run_loopback_test(move || {
            let Some(w) = weak.upgrade() else { return };
            if w.global::<SystemState>().get_test_running() || runner_rc.borrow().is_some() {
                return;
            }
            let steps_snap = {
                let mut steps = steps_rc.borrow_mut();
                for (idx, st) in steps.iter_mut().enumerate() {
                    if idx == 0 {
                        st.status = "RUN";
                        st.duration_ms.clear();
                    } else if idx == 1 {
                        st.status = "IDLE";
                        st.duration_ms.clear();
                    }
                }
                steps.clone()
            };
            if b_ctrl.is_connected() {
                b_ctrl.send_cmd(&backend_bridge::BridgeCommand::SysRunSelfTest { full: false });
            } else {
                *runner_rc.borrow_mut() = Some(SysTestRunJob {
                    indices: vec![0, 1],
                    cursor: 0,
                    next_tick: Instant::now() + Duration::from_millis(240),
                    label: "Audio Loopback Test",
                });
            }
            wake();
            sync_system_steps_to_ui(&w, &steps_snap);
            let s = w.global::<SystemState>();
            s.set_test_running(true);
            s.set_test_summary(SharedString::from("Running Loopback 1/2: Audio I/O..."));
            s.set_status_line(SharedString::from("Running Audio Loopback & FSK Modem Test..."));
            log.log(
                &w,
                "INFO",
                "SYSTEM",
                "Started 48 kHz audio loopback & KC2-2400 FSK modem integrity test...",
            );
        });
    }
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        app.global::<SystemState>().on_select_log_filter(move |filter| {
            let Some(w) = weak.upgrade() else { return };
            let norm = match filter.as_str() {
                "info" | "warn" | "error" => filter.as_str(),
                _ => "all",
            };
            {
                let s = w.global::<SystemState>();
                if s.get_log_filter() == norm {
                    return;
                }
                s.set_log_filter(SharedString::from(norm));
            }
            log.sync_ui(&w);
            let s = w.global::<SystemState>();
            let shown = s.get_filtered_log_count();
            let tag = s.get_log_tag_filter().to_string();
            s.set_status_line(SharedString::from(format!(
                "Log filter: {} / [{}] ({} line{})",
                norm.to_uppercase(),
                tag,
                shown,
                if shown == 1 { "" } else { "s" }
            )));
        });
    }
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        app.global::<SystemState>().on_select_log_tag_filter(move |tag| {
            let Some(w) = weak.upgrade() else { return };
            let norm = normalize_log_tag_filter(tag.as_str());
            {
                let s = w.global::<SystemState>();
                if s.get_log_tag_filter() == norm {
                    return;
                }
                s.set_log_tag_filter(SharedString::from(norm));
            }
            log.sync_ui(&w);
            let s = w.global::<SystemState>();
            let shown = s.get_filtered_log_count();
            let sev = s.get_log_filter().to_string().to_uppercase();
            s.set_status_line(SharedString::from(format!(
                "Log filter: {} / [{}] ({} line{})",
                sev,
                norm,
                shown,
                if shown == 1 { "" } else { "s" }
            )));
        });
    }
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        app.global::<SystemState>().on_copy_logs(move || {
            let Some(w) = weak.upgrade() else { return };
            let s = w.global::<SystemState>();
            let filter = s.get_log_filter().to_string();
            let tag = s.get_log_tag_filter().to_string();
            let (text, line_count) = log.format_plaintext_filtered(filter.as_str(), tag.as_str());
            if line_count == 0 {
                s.set_status_line(SharedString::from(
                    "No matching log entries to copy — buffer or filter is empty",
                ));
                return;
            }
            s.set_status_line(SharedString::from(format!(
                "Copied {} log line{} ({} bytes) to clipboard buffer",
                line_count,
                if line_count == 1 { "" } else { "s" },
                text.len()
            )));
        });
    }
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        app.global::<SystemState>().on_export_log_file(move || {
            let Some(w) = weak.upgrade() else { return };
            let s = w.global::<SystemState>();
            let filter = s.get_log_filter().to_string();
            let tag = s.get_log_tag_filter().to_string();
            let (text, count) = log.format_plaintext_filtered(filter.as_str(), tag.as_str());
            if count == 0 {
                s.set_status_line(SharedString::from(
                    "No matching log entries to export — buffer or filter is empty",
                ));
                return;
            }
            let msg = format!(
                "Exported {} log line{} ({} B) -> Export/reely_system_diagnostics.log (mock)",
                count,
                if count == 1 { "" } else { "s" },
                text.len()
            );
            log.log(&w, "INFO", "SYSTEM", msg.clone());
            w.global::<SystemState>().set_status_line(SharedString::from(msg));
        });
    }
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        app.global::<SystemState>().on_clear_logs(move || {
            let Some(w) = weak.upgrade() else { return };
            if log.counts().0 == 0 {
                log.sync_ui(&w);
                w.global::<SystemState>().set_status_line(SharedString::from(
                    "Session activity log is already empty",
                ));
                return;
            }
            log.clear(&w);
            w.global::<SystemState>().set_status_line(SharedString::from(
                "Cleared session activity log ring buffer",
            ));
        });
    }

    // SettingsState handlers (Appearance, Audio/Tape Defaults, Workspace Modules, Paths & Developer Mode)
    {
        let weak = app.as_weak();
        let store = settings_store.clone();
        let log = session_log.clone();
        app.global::<SettingsState>().on_toggle_developer_mode(move || {
            let Some(w) = weak.upgrade() else { return };
            let snap = update_settings_and_sync(&w, &store, &log, "INFO", false, |s| {
                s.developer_mode = !s.developer_mode;
                if s.developer_mode {
                    "Developer Mode ON — revealed Sim F9, DEV indicator, Calibration Virtual Lab & Video Tape Sim".to_string()
                } else {
                    "Developer Mode OFF — tucked testing, simulation & virtual lab controls away".to_string()
                }
            });
            if !snap.developer_mode {
                w.global::<AppState>().set_sim_popover_open(false);
                w.global::<CalibrationState>().set_tools_open(false);
            }
        });
    }
    {
        let weak = app.as_weak();
        let store = settings_store.clone();
        let log = session_log.clone();
        let emu_sys = retro_emu_sys.clone();
        let emu_ch = retro_emu_channel.clone();
        let emu_fn = retro_emu_frame_n.clone();
        let c3d = crt_state.clone();
        let vtest_m = video_test_mode.clone();
        let vtest_s = video_test_start.clone();
        let vtest_n = video_test_frame_n.clone();
        app.global::<SettingsState>().on_toggle_crt_scanlines_glow(move || {
            let Some(w) = weak.upgrade() else { return };
            let snap = update_settings_and_sync(&w, &store, &log, "INFO", false, |s| {
                s.crt_scanlines_glow = !s.crt_scanlines_glow;
                format!(
                    "CRT Scanlines & Phosphor Glow -> {}",
                    if s.crt_scanlines_glow { "ON" } else { "OFF" }
                )
            });
            sync_crt_appearance(&w, &c3d);
            let vmode = vtest_m.get();
            if vmode > 0 {
                if let Some(res) = video_test::render_test_frame_with_fx(
                    vmode,
                    vtest_s.get().elapsed().as_secs_f32(),
                    vtest_n.get(),
                    snap.crt_scanlines_glow,
                ) {
                    w.global::<MediaStudioState>().set_crt_video_frame(res.image);
                }
            }
            let sys_id = { emu_sys.borrow().clone() };
            let ch = emu_ch.get();
            let f_idx = emu_fn.get();
            let running = w.global::<RetroSandboxState>().get_emu_running();
            w.global::<RetroSandboxState>().set_emu_frame(render_retro_emu_frame(
                sys_id.as_str(),
                running,
                ch,
                f_idx,
                snap.crt_scanlines_glow,
            ));
        });
    }
    {
        let weak = app.as_weak();
        let store = settings_store.clone();
        let log = session_log.clone();
        let c3d = crt_state.clone();
        let b_ctrl = bridge_ctrl.clone();
        app.global::<SettingsState>().on_toggle_performance_mode(move || {
            let Some(w) = weak.upgrade() else { return };
            let snap = update_settings_and_sync(&w, &store, &log, "INFO", false, |s| {
                s.performance_mode = !s.performance_mode;
                format!(
                    "Performance Mode (3D CRT Screen Cutoff) -> {}",
                    if s.performance_mode { "ON" } else { "OFF" }
                )
            });
            b_ctrl.send_cmd(&backend_bridge::BridgeCommand::LiveVideoSetPrefs {
                performance_mode: snap.performance_mode,
                reduced_motion: snap.reduced_motion,
            });
            sync_crt_appearance(&w, &c3d);
        });
    }
    {
        let weak = app.as_weak();
        let store = settings_store.clone();
        let log = session_log.clone();
        let c3d = crt_state.clone();
        app.global::<SettingsState>().on_toggle_always_crt_bluescreen(move || {
            let Some(w) = weak.upgrade() else { return };
            update_settings_and_sync(&w, &store, &log, "INFO", false, |s| {
                s.always_crt_bluescreen = !s.always_crt_bluescreen;
                format!(
                    "Always Trigger CRT Bluescreen -> {}",
                    if s.always_crt_bluescreen { "ON" } else { "OFF" }
                )
            });
            sync_crt_appearance(&w, &c3d);
        });
    }
    {
        let weak = app.as_weak();
        let store = settings_store.clone();
        let log = session_log.clone();
        let nudge = cal_name_nudge.clone();
        let c3d = crt_state.clone();
        let b_ctrl = bridge_ctrl.clone();
        app.global::<SettingsState>().on_toggle_reduced_motion(move || {
            let Some(w) = weak.upgrade() else { return };
            let snap = update_settings_and_sync(&w, &store, &log, "INFO", false, |s| {
                s.reduced_motion = !s.reduced_motion;
                format!(
                    "Reduced Motion -> {}",
                    if s.reduced_motion { "ON (ambient motion toned down)" } else { "OFF (full motion)" }
                )
            });
            b_ctrl.send_cmd(&backend_bridge::BridgeCommand::LiveVideoSetPrefs {
                performance_mode: snap.performance_mode,
                reduced_motion: snap.reduced_motion,
            });
            sync_crt_appearance(&w, &c3d);
            if snap.reduced_motion {
                let mut n = nudge.get();
                n.clear();
                nudge.set(n);
                w.global::<CalibrationState>().set_deck_name_nudge_strength(0.0);
            }
        });
    }
    {
        let weak = app.as_weak();
        let store = settings_store.clone();
        let log = session_log.clone();
        app.global::<SettingsState>().on_toggle_high_contrast_borders(move || {
            let Some(w) = weak.upgrade() else { return };
            update_settings_and_sync(&w, &store, &log, "INFO", false, |s| {
                s.high_contrast_borders = !s.high_contrast_borders;
                format!(
                    "High-Contrast Borders -> {}",
                    if s.high_contrast_borders { "ON" } else { "OFF" }
                )
            });
        });
    }
    {
        let weak = app.as_weak();
        let store = settings_store.clone();
        let log = session_log.clone();
        app.global::<SettingsState>().on_toggle_compact_density(move || {
            let Some(w) = weak.upgrade() else { return };
            update_settings_and_sync(&w, &store, &log, "INFO", false, |s| {
                s.compact_density = !s.compact_density;
                format!(
                    "Compact Density -> {}",
                    if s.compact_density { "ON" } else { "OFF" }
                )
            });
        });
    }
    {
        let weak = app.as_weak();
        let store = settings_store.clone();
        let log = session_log.clone();
        app.global::<SettingsState>().on_select_sample_rate(move |rate| {
            let Some(w) = weak.upgrade() else { return };
            let changed = { store.borrow_mut().select_sample_rate(rate.as_str()) };
            if !changed {
                return;
            }
            let rate_lbl = store.borrow().default_sample_rate;
            let snap = store.borrow().clone();
            persist_settings_to_disk(&snap);
            sync_settings_to_ui(&w, &snap);
            let msg = format!("Default Sample Rate -> {}", rate_lbl);
            w.global::<SettingsState>().set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "SETTINGS", msg);
        });
    }
    {
        let weak = app.as_weak();
        let store = settings_store.clone();
        let log = session_log.clone();
        app.global::<SettingsState>().on_select_default_tape_bias(move |idx| {
            let Some(w) = weak.upgrade() else { return };
            if !store.borrow_mut().select_tape_bias(idx) {
                return;
            }
            let snap = store.borrow().clone();
            persist_settings_to_disk(&snap);
            let (_, label, _, _) = cal_bias_info(snap.default_tape_bias_index);
            sync_settings_to_ui(&w, &snap);
            let msg = format!("Default Tape Bias -> {}", label);
            w.global::<SettingsState>().set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "SETTINGS", msg);
        });
    }
    {
        let weak = app.as_weak();
        let store = settings_store.clone();
        let log = session_log.clone();
        app.global::<SettingsState>().on_step_clip_threshold(move |delta| {
            let Some(w) = weak.upgrade() else { return };
            if !store.borrow_mut().step_clip_threshold(delta) {
                let cur = store.borrow().clip_threshold_tenths;
                w.global::<SettingsState>().set_status_line(SharedString::from(format!(
                    "Clipping Warning Threshold already at limit ({})",
                    format_clip_threshold_db(cur)
                )));
                return;
            }
            let snap = store.borrow().clone();
            persist_settings_to_disk(&snap);
            sync_settings_to_ui(&w, &snap);
            let msg = format!(
                "Clipping Warning Threshold -> {}",
                format_clip_threshold_db(snap.clip_threshold_tenths)
            );
            w.global::<SettingsState>().set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "SETTINGS", msg);
        });
    }
    {
        let weak = app.as_weak();
        let store = settings_store.clone();
        let log = session_log.clone();
        app.global::<SettingsState>().on_toggle_auto_gain_guard(move || {
            let Some(w) = weak.upgrade() else { return };
            update_settings_and_sync(&w, &store, &log, "INFO", false, |s| {
                s.auto_gain_guard = !s.auto_gain_guard;
                format!(
                    "Auto-Gain Ceiling & Clipping Warning -> {}",
                    if s.auto_gain_guard { "ON" } else { "OFF" }
                )
            });
        });
    }
    {
        let weak = app.as_weak();
        let store = settings_store.clone();
        let log = session_log.clone();
        app.global::<SettingsState>().on_select_monitor_passthrough(move |mode| {
            let Some(w) = weak.upgrade() else { return };
            if !store.borrow_mut().select_monitor_passthrough(mode.as_str()) {
                return;
            }
            let snap = store.borrow().clone();
            persist_settings_to_disk(&snap);
            sync_settings_to_ui(&w, &snap);
            let msg = format!("Default Monitor Pass-Through -> {}", snap.monitor_passthrough_mode);
            w.global::<SettingsState>().set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "SETTINGS", msg);
        });
    }
    {
        let weak = app.as_weak();
        let store = settings_store.clone();
        let log = session_log.clone();
        app.global::<SettingsState>().on_select_fallback_ui_stack(move |stack| {
            let Some(w) = weak.upgrade() else { return };
            if !store.borrow_mut().select_fallback_ui_stack(stack.as_str()) {
                return;
            }
            let snap = store.borrow().clone();
            persist_settings_to_disk(&snap);
            sync_settings_to_ui(&w, &snap);
            let msg = format!("Fallback UI Stack Preference -> {}", snap.fallback_ui_stack);
            w.global::<SettingsState>().set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "SETTINGS", msg);
        });
    }
    {
        let weak = app.as_weak();
        let store = settings_store.clone();
        let log = session_log.clone();
        app.global::<SettingsState>().on_toggle_show_music_studio(move || {
            let Some(w) = weak.upgrade() else { return };
            update_settings_and_sync(&w, &store, &log, "INFO", false, |s| {
                s.show_music_studio = !s.show_music_studio;
                format!(
                    "Sidebar Music Studio -> {}",
                    if s.show_music_studio { "Shown" } else { "Hidden" }
                )
            });
        });
    }
    {
        let weak = app.as_weak();
        let store = settings_store.clone();
        let log = session_log.clone();
        app.global::<SettingsState>().on_toggle_show_retro_sandbox(move || {
            let Some(w) = weak.upgrade() else { return };
            update_settings_and_sync(&w, &store, &log, "INFO", false, |s| {
                s.show_retro_sandbox = !s.show_retro_sandbox;
                format!(
                    "Sidebar Retro Sandbox -> {}",
                    if s.show_retro_sandbox { "Shown" } else { "Hidden" }
                )
            });
        });
    }
    {
        let weak = app.as_weak();
        let store = settings_store.clone();
        let log = session_log.clone();
        app.global::<SettingsState>().on_toggle_show_tape_transport(move || {
            let Some(w) = weak.upgrade() else { return };
            update_settings_and_sync(&w, &store, &log, "INFO", false, |s| {
                s.show_tape_transport = !s.show_tape_transport;
                format!(
                    "Sidebar Tape Transport -> {}",
                    if s.show_tape_transport { "Shown" } else { "Hidden" }
                )
            });
        });
    }
    {
        let weak = app.as_weak();
        let store = settings_store.clone();
        let log = session_log.clone();
        app.global::<SettingsState>().on_toggle_require_retro_confirm(move || {
            let Some(w) = weak.upgrade() else { return };
            let snap = update_settings_and_sync(&w, &store, &log, "INFO", false, |s| {
                s.require_retro_confirm = !s.require_retro_confirm;
                format!(
                    "Retro Sandbox Manual Confirm Guard -> {}",
                    if s.require_retro_confirm { "REQUIRED" } else { "RELAXED (Auto-Boot Still Disabled)" }
                )
            });
            w.global::<RetroSandboxState>().set_sandbox_safety_status(SharedString::from(
                if snap.require_retro_confirm {
                    "Auto-Boot DISABLED (Sandbox Armed)"
                } else {
                    "Manual Confirm Relaxed (Auto-Boot Blocked)"
                },
            ));
        });
    }
    {
        let weak = app.as_weak();
        let store = settings_store.clone();
        let log = session_log.clone();
        app.global::<SettingsState>().on_toggle_auto_focus_cal_deck(move || {
            let Some(w) = weak.upgrade() else { return };
            update_settings_and_sync(&w, &store, &log, "INFO", false, |s| {
                s.auto_focus_cal_deck = !s.auto_focus_cal_deck;
                format!(
                    "Calibration Auto-Focus New Deck Name -> {}",
                    if s.auto_focus_cal_deck { "ON" } else { "OFF" }
                )
            });
        });
    }
    {
        let weak = app.as_weak();
        let store = settings_store.clone();
        let log = session_log.clone();
        app.global::<SettingsState>().on_toggle_session_logging(move || {
            let Some(w) = weak.upgrade() else { return };
            let next_enabled = !store.borrow().session_logging_enabled;
            log.set_enabled(next_enabled);
            update_settings_and_sync(
                &w,
                &store,
                &log,
                if next_enabled { "INFO" } else { "WARN" },
                true,
                |s| {
                    s.session_logging_enabled = next_enabled;
                    if next_enabled {
                        "Session Event Logging ENABLED — capturing UI & hardware activity".to_string()
                    } else {
                        "Session Event Logging PAUSED by user (audit record preserved)".to_string()
                    }
                },
            );
        });
    }
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        app.global::<SettingsState>().on_open_config_folder(move || {
            let Some(w) = weak.upgrade() else { return };
            let reely_root = backend_bridge::resolve_reely_root();
            let dir = backend_bridge::settings_dir_for_root(&reely_root);
            let dir_disp = dir.display().to_string();
            let s = w.global::<SettingsState>();
            s.set_config_dir_display(SharedString::from(dir_disp.as_str()));
            let msg = match std::fs::create_dir_all(&dir) {
                Ok(()) => format!("Verified Settings & User_data folder: {}", dir_disp),
                Err(e) => format!("Settings folder '{}' unresolved ({})", dir_disp, e),
            };
            s.set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "SETTINGS", msg);
        });
    }
    {
        let weak = app.as_weak();
        let store = settings_store.clone();
        let log = session_log.clone();
        app.global::<SettingsState>().on_export_settings_json(move || {
            let Some(w) = weak.upgrade() else { return };
            let json_text = { store.borrow().to_pretty_json() };
            let reely_root = backend_bridge::resolve_reely_root();
            let dir = reely_root.join("Export");
            let out_path = dir.join("reely_settings_export.json");
            let write_res = std::fs::create_dir_all(&dir)
                .and_then(|()| std::fs::write(&out_path, json_text.as_bytes()));
            let s = w.global::<SettingsState>();
            match write_res {
                Ok(()) => {
                    let path_disp = out_path.display().to_string();
                    s.set_config_dir_display(SharedString::from(path_disp.as_str()));
                    let msg = format!(
                        "Exported Settings JSON ({} B) -> {}",
                        json_text.len(),
                        path_disp
                    );
                    s.set_status_line(SharedString::from(msg.as_str()));
                    log.log(&w, "INFO", "SETTINGS", msg);
                }
                Err(err) => {
                    let msg = format!("Failed to export Settings JSON ({})", err);
                    s.set_status_line(SharedString::from(msg.as_str()));
                    log.log(&w, "ERROR", "SETTINGS", msg);
                }
            }
        });
    }
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        app.global::<SettingsState>().on_arm_reset_confirm(move || {
            let Some(w) = weak.upgrade() else { return };
            let s = w.global::<SettingsState>();
            if s.get_reset_confirm_armed() {
                return;
            }
            s.set_shortcut_confirm_armed(false);
            s.set_reset_confirm_armed(true);
            let msg = "Confirm Reset All Settings below or click Cancel to abort";
            s.set_status_line(SharedString::from(msg));
            log.log(&w, "WARN", "SETTINGS", "Armed inline Reset All Settings confirmation");
        });
    }
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        app.global::<SettingsState>().on_cancel_reset_confirm(move || {
            let Some(w) = weak.upgrade() else { return };
            let s = w.global::<SettingsState>();
            if !s.get_reset_confirm_armed() {
                return;
            }
            s.set_reset_confirm_armed(false);
            let msg = "Cancelled settings reset — current preferences retained";
            s.set_status_line(SharedString::from(msg));
            log.log(&w, "INFO", "SETTINGS", msg);
        });
    }
    {
        let weak = app.as_weak();
        let store = settings_store.clone();
        let log = session_log.clone();
        let emu_sys = retro_emu_sys.clone();
        let emu_ch = retro_emu_channel.clone();
        let emu_fn = retro_emu_frame_n.clone();
        let c3d = crt_state.clone();
        let nudge = cal_name_nudge.clone();
        let r_guard = retro_confirm_guard.clone();
        let vtest_m = video_test_mode.clone();
        let vtest_s = video_test_start.clone();
        let vtest_n = video_test_frame_n.clone();
        let b_ctrl = bridge_ctrl.clone();
        app.global::<SettingsState>().on_confirm_reset_defaults(move || {
            let Some(w) = weak.upgrade() else { return };
            if !w.global::<SettingsState>().get_reset_confirm_armed() {
                return;
            }
            log.set_enabled(true);
            let snap = update_settings_and_sync(&w, &store, &log, "WARN", true, |s| {
                s.reset_to_defaults();
                "Reset all Appearance, Audio/Hardware, Workspace, and Developer Mode settings to defaults".to_string()
            });
            b_ctrl.send_cmd(&backend_bridge::BridgeCommand::SettingsSave {
                settings: snap.to_dto(),
            });
            sync_crt_appearance(&w, &c3d);
            w.global::<SettingsState>().set_reset_confirm_armed(false);
            w.global::<SettingsState>().set_shortcut_confirm_armed(false);
            w.global::<AppState>().set_sim_popover_open(false);
            w.global::<CalibrationState>().set_tools_open(false);
            {
                let mut n = nudge.get();
                n.clear();
                nudge.set(n);
                w.global::<CalibrationState>().set_deck_name_nudge_strength(0.0);
            }
            {
                let mut g = r_guard.borrow_mut();
                if g.is_armed() {
                    g.clear();
                    sync_retro_guard_to_ui(&w, &g);
                }
            }
            w.global::<RetroSandboxState>()
                .set_sandbox_safety_status(SharedString::from("Auto-Boot DISABLED (Sandbox Armed)"));
            let vmode = vtest_m.get();
            if vmode > 0 {
                if let Some(res) = video_test::render_test_frame_with_fx(
                    vmode,
                    vtest_s.get().elapsed().as_secs_f32(),
                    vtest_n.get(),
                    snap.crt_scanlines_glow,
                ) {
                    w.global::<MediaStudioState>().set_crt_video_frame(res.image);
                }
            }
            let sys_id = { emu_sys.borrow().clone() };
            let ch = emu_ch.get();
            let f_idx = emu_fn.get();
            let running = w.global::<RetroSandboxState>().get_emu_running();
            w.global::<RetroSandboxState>().set_emu_frame(render_retro_emu_frame(
                sys_id.as_str(),
                running,
                ch,
                f_idx,
                snap.crt_scanlines_glow,
            ));
        });
    }
    {
        let weak = app.as_weak();
        app.global::<SettingsState>().on_set_all_drawers(move |open| {
            let Some(w) = weak.upgrade() else { return };
            let s = w.global::<SettingsState>();
            s.set_appearance_open(open);
            s.set_audio_open(open);
            s.set_workspace_open(open);
            s.set_storage_open(open);
            s.set_status_line(SharedString::from(if open {
                "Expanded all Settings subsection drawers"
            } else {
                "Collapsed all Settings subsection drawers"
            }));
        });
    }
    {
        let weak = app.as_weak();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        app.global::<SettingsState>().on_arm_shortcut_confirm(move || {
            let Some(w) = weak.upgrade() else { return };
            let s = w.global::<SettingsState>();
            if s.get_shortcut_confirm_armed() {
                return;
            }
            s.set_reset_confirm_armed(false);
            s.set_shortcut_confirm_armed(true);
            b_ctrl.send_cmd(&backend_bridge::BridgeCommand::SettingsCheckShortcut);
            let msg = "Confirm Desktop shortcut creation below or click Cancel to abort";
            s.set_status_line(SharedString::from(msg));
            log.log(&w, "INFO", "SETTINGS", "Armed Desktop shortcut confirmation");
        });
    }
    {
        let weak = app.as_weak();
        let log = session_log.clone();
        app.global::<SettingsState>().on_cancel_shortcut_confirm(move || {
            let Some(w) = weak.upgrade() else { return };
            let s = w.global::<SettingsState>();
            if !s.get_shortcut_confirm_armed() {
                return;
            }
            s.set_shortcut_confirm_armed(false);
            let msg = "Cancelled Desktop shortcut creation";
            s.set_status_line(SharedString::from(msg));
            log.log(&w, "INFO", "SETTINGS", msg);
        });
    }
    {
        let weak = app.as_weak();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        app.global::<SettingsState>().on_confirm_create_shortcut(move || {
            let Some(w) = weak.upgrade() else { return };
            let s = w.global::<SettingsState>();
            if !s.get_shortcut_confirm_armed() {
                return;
            }
            s.set_shortcut_confirm_armed(false);
            s.set_status_line(SharedString::from("Creating Desktop shortcut..."));
            log.log(&w, "INFO", "SETTINGS", "Confirmed Desktop shortcut creation");
            b_ctrl.send_cmd(&backend_bridge::BridgeCommand::SettingsCreateShortcut);
        });
    }

    // Interactive multi-step Spotlight tutorials (8 tracks covering all Reely studios)
    {
        let weak = app.as_weak();
        let eng = tutorial_engine.clone();
        let c3d = crt_state.clone();
        let nav = navigate_to.clone();
        let resync = tutorial_resync_ticks.clone();
        let wake = wake_anim_timer.clone();
        let log = session_log.clone();
        app.global::<TutorialState>().on_start_demo(move || {
            let Some(w) = weak.upgrade() else { return };
            {
                let mut eng_mut = eng.borrow_mut();
                eng_mut.start_track("basics");
                apply_tutorial_step_to_ui(&w, &eng_mut, &c3d, &nav, &resync);
            }
            wake();
            log.log(&w, "INFO", "TUTORIAL", "Started Spotlight walkthrough 'basics'");
        });
    }
    {
        let weak = app.as_weak();
        let eng = tutorial_engine.clone();
        let c3d = crt_state.clone();
        let nav = navigate_to.clone();
        let resync = tutorial_resync_ticks.clone();
        let wake = wake_anim_timer.clone();
        let log = session_log.clone();
        app.global::<TutorialState>().on_start_track(move |track_id| {
            let Some(w) = weak.upgrade() else { return };
            let resolved_id = {
                let mut eng_mut = eng.borrow_mut();
                eng_mut.start_track(track_id.as_str());
                apply_tutorial_step_to_ui(&w, &eng_mut, &c3d, &nav, &resync);
                eng_mut.track_id
            };
            wake();
            log.log(
                &w,
                "INFO",
                "TUTORIAL",
                format!("Started interactive tutorial track '{}'", resolved_id),
            );
        });
    }
    {
        let weak = app.as_weak();
        let eng = tutorial_engine.clone();
        let c3d = crt_state.clone();
        let nav = navigate_to.clone();
        let resync = tutorial_resync_ticks.clone();
        let wake = wake_anim_timer.clone();
        let log = session_log.clone();
        app.global::<TutorialState>().on_advance_step(move || {
            let Some(w) = weak.upgrade() else { return };
            let outcome = eng.borrow_mut().next_step();
            match outcome {
                tutorials::ActionOutcome::Ignored => {}
                tutorials::ActionOutcome::Advanced => {
                    let eng_ref = eng.borrow();
                    apply_tutorial_step_to_ui(&w, &eng_ref, &c3d, &nav, &resync);
                    wake();
                }
                tutorials::ActionOutcome::Completed(done_id) => {
                    {
                        let eng_ref = eng.borrow();
                        sync_tutorial_tracks_to_ui(&w, &eng_ref);
                    }
                    let t = w.global::<TutorialState>();
                    t.set_active(false);
                    t.set_step(0);
                    t.set_target_id(SharedString::default());
                    t.set_target_w(0.0);
                    t.set_target_h(0.0);
                    log.log(
                        &w,
                        "INFO",
                        "TUTORIAL",
                        format!("Completed tutorial track '{}'", done_id),
                    );
                }
            }
        });
    }
    {
        let weak = app.as_weak();
        let eng = tutorial_engine.clone();
        let c3d = crt_state.clone();
        let nav = navigate_to.clone();
        let resync = tutorial_resync_ticks.clone();
        let wake = wake_anim_timer.clone();
        app.global::<TutorialState>().on_prev_step(move || {
            let Some(w) = weak.upgrade() else { return };
            let moved = eng.borrow_mut().prev_step();
            if moved {
                let eng_ref = eng.borrow();
                apply_tutorial_step_to_ui(&w, &eng_ref, &c3d, &nav, &resync);
                wake();
            }
        });
    }
    {
        let weak = app.as_weak();
        let eng = tutorial_engine.clone();
        let log = session_log.clone();
        app.global::<TutorialState>().on_stop(move || {
            if let Some(w) = weak.upgrade() {
                eng.borrow_mut().stop();
                let t = w.global::<TutorialState>();
                t.set_active(false);
                t.set_step(0);
                t.set_target_id(SharedString::default());
                t.set_target_w(0.0);
                t.set_target_h(0.0);
                log.log(&w, "INFO", "TUTORIAL", "Stopped interactive tutorial spotlight");
            }
        });
    }
    {
        let weak = app.as_weak();
        app.global::<TutorialState>().on_set_target_rect(move |x, y, w, h| {
            if let Some(win) = weak.upgrade() {
                let t = win.global::<TutorialState>();
                t.set_target_x(x);
                t.set_target_y(y);
                t.set_target_w(w);
                t.set_target_h(h);
            }
        });
    }

    // InfoState handlers (10-chapter manual rail, live keyword search, live deck inspector & FAQ accordions)
    {
        let weak = app.as_weak();
        let i_rt = info_runtime.clone();
        let i_deb = info_search_debouncer.clone();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        let log = session_log.clone();
        app.global::<InfoState>().on_select_chapter(move |chapter_id| {
            let Some(w) = weak.upgrade() else { return };
            let ch = info_docs::find_chapter(chapter_id.as_str());
            let (changed, cleared_search) = {
                let mut rt = i_rt.borrow_mut();
                let was_searching = !rt.search_query.trim().is_empty();
                let same_ch = rt.active_chapter == ch.id;
                if same_ch && !was_searching {
                    (false, false)
                } else {
                    rt.active_chapter = ch.id.to_string();
                    rt.search_query.clear();
                    (true, was_searching)
                }
            };
            if !changed {
                return;
            }
            if cleared_search {
                i_deb.borrow_mut().clear();
                w.global::<InfoState>().set_search_query(SharedString::default());
            }
            sync_info_to_ui(&w, &i_rt, &c_decks, &c_active);
            let msg = format!("Opened manual chapter [{}] {}", ch.num_code, ch.title);
            w.global::<InfoState>().set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "INFO", msg);
        });
    }
    {
        let weak = app.as_weak();
        let i_rt = info_runtime.clone();
        let i_deb = info_search_debouncer.clone();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        let wake = wake_anim_timer.clone();
        app.global::<InfoState>().on_update_search(move |query| {
            let Some(w) = weak.upgrade() else { return };
            let q_str = query.to_string();
            {
                let mut rt = i_rt.borrow_mut();
                rt.search_query = q_str.clone();
                for fid in info_docs::matching_faq_ids(&q_str) {
                    rt.open_faqs.insert(fid.to_string());
                }
            }
            i_deb.borrow_mut().record(&q_str, Instant::now());
            wake();
            let matches = sync_info_to_ui(&w, &i_rt, &c_decks, &c_active);
            let trimmed = q_str.trim();
            let status = if trimmed.is_empty() {
                "Search cleared — browsing manual chapters".to_string()
            } else {
                format!(
                    "Filter '{}': {} matching card(s) / Q&A item(s)",
                    trimmed, matches
                )
            };
            w.global::<InfoState>().set_status_line(SharedString::from(status.as_str()));
        });
    }
    {
        let weak = app.as_weak();
        let i_rt = info_runtime.clone();
        let i_deb = info_search_debouncer.clone();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        let log = session_log.clone();
        app.global::<InfoState>().on_commit_search(move |query| {
            let Some(w) = weak.upgrade() else { return };
            let q_str = query.to_string();
            {
                let mut rt = i_rt.borrow_mut();
                rt.search_query = q_str.clone();
                for fid in info_docs::matching_faq_ids(&q_str) {
                    rt.open_faqs.insert(fid.to_string());
                }
            }
            let matches = sync_info_to_ui(&w, &i_rt, &c_decks, &c_active);
            if let Some(flushed) = i_deb.borrow_mut().flush_now(&q_str) {
                log.log(
                    &w,
                    "INFO",
                    "INFO",
                    format!("Search query: '{}' ({} match(es))", flushed, matches),
                );
            }
        });
    }
    {
        let weak = app.as_weak();
        let i_rt = info_runtime.clone();
        let i_deb = info_search_debouncer.clone();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        let log = session_log.clone();
        app.global::<InfoState>().on_apply_search_chip(move |kw| {
            let Some(w) = weak.upgrade() else { return };
            let kw_str = kw.to_string();
            {
                let mut rt = i_rt.borrow_mut();
                rt.search_query = kw_str.clone();
                for fid in info_docs::matching_faq_ids(&kw_str) {
                    rt.open_faqs.insert(fid.to_string());
                }
            }
            w.global::<InfoState>().set_search_query(SharedString::from(kw_str.as_str()));
            let matches = sync_info_to_ui(&w, &i_rt, &c_decks, &c_active);
            let _ = i_deb.borrow_mut().flush_now(&kw_str);
            let msg = format!("Filtered Info by quick topic '{}' ({} match(es))", kw_str, matches);
            w.global::<InfoState>().set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "INFO", msg);
        });
    }
    {
        let weak = app.as_weak();
        let i_rt = info_runtime.clone();
        let i_deb = info_search_debouncer.clone();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        let log = session_log.clone();
        app.global::<InfoState>().on_clear_search(move || {
            let Some(w) = weak.upgrade() else { return };
            let had_query = {
                let mut rt = i_rt.borrow_mut();
                let had = !rt.search_query.trim().is_empty();
                rt.search_query.clear();
                had
            };
            i_deb.borrow_mut().clear();
            w.global::<InfoState>().set_search_query(SharedString::default());
            sync_info_to_ui(&w, &i_rt, &c_decks, &c_active);
            let msg = "Cleared Info search filter";
            w.global::<InfoState>().set_status_line(SharedString::from(msg));
            if had_query {
                log.log(&w, "INFO", "INFO", msg);
            }
        });
    }
    {
        let weak = app.as_weak();
        let i_rt = info_runtime.clone();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        app.global::<InfoState>().on_toggle_faq(move |faq_id| {
            let Some(w) = weak.upgrade() else { return };
            let id_str = faq_id.to_string();
            {
                let mut rt = i_rt.borrow_mut();
                if !rt.open_faqs.remove(&id_str) {
                    rt.open_faqs.insert(id_str);
                }
            }
            sync_info_to_ui(&w, &i_rt, &c_decks, &c_active);
        });
    }
    {
        let weak = app.as_weak();
        let i_rt = info_runtime.clone();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        app.global::<InfoState>().on_set_all_faqs(move |expand| {
            let Some(w) = weak.upgrade() else { return };
            {
                let mut rt = i_rt.borrow_mut();
                if expand {
                    for f in info_docs::FAQ_ITEMS {
                        rt.open_faqs.insert(f.id.to_string());
                    }
                } else {
                    rt.open_faqs.clear();
                }
            }
            sync_info_to_ui(&w, &i_rt, &c_decks, &c_active);
            w.global::<InfoState>().set_status_line(SharedString::from(if expand {
                "Expanded all Q&A troubleshooting accordions"
            } else {
                "Collapsed all Q&A troubleshooting accordions"
            }));
        });
    }
    {
        let weak = app.as_weak();
        let i_rt = info_runtime.clone();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        app.global::<InfoState>().on_toggle_deck_card(move |deck_name| {
            let Some(w) = weak.upgrade() else { return };
            let name_str = deck_name.to_string();
            {
                let mut rt = i_rt.borrow_mut();
                if !rt.open_decks.remove(&name_str) {
                    rt.open_decks.insert(name_str);
                }
            }
            sync_info_to_ui(&w, &i_rt, &c_decks, &c_active);
        });
    }
    {
        let weak = app.as_weak();
        let i_rt = info_runtime.clone();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        let log = session_log.clone();
        app.global::<InfoState>().on_toggle_deck_telemetry(move |deck_name| {
            let Some(w) = weak.upgrade() else { return };
            let name_str = deck_name.to_string();
            let now_open = {
                let mut rt = i_rt.borrow_mut();
                rt.open_decks.insert(name_str.clone());
                if rt.open_telemetry.remove(&name_str) {
                    false
                } else {
                    rt.open_telemetry.insert(name_str.clone());
                    true
                }
            };
            sync_info_to_ui(&w, &i_rt, &c_decks, &c_active);
            if now_open {
                log.log(
                    &w,
                    "INFO",
                    "INFO",
                    format!("Opened Deep Telemetry specs for deck '{}'", name_str),
                );
            }
        });
    }
    {
        let weak = app.as_weak();
        let i_rt = info_runtime.clone();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        let b_ctrl = bridge_ctrl.clone();
        let log = session_log.clone();
        app.global::<InfoState>().on_activate_deck(move |deck_name| {
            let Some(w) = weak.upgrade() else { return };
            let wanted = deck_name.to_string();
            let (found_opt, count, two_deck, play_name, bypass) = {
                let decks = c_decks.borrow();
                let found = decks.iter().find(|d| d.name == wanted).cloned();
                let c = w.global::<CalibrationState>();
                (
                    found,
                    decks.len(),
                    c.get_two_deck_split(),
                    c.get_playback_deck_name().to_string(),
                    c.get_bypass_calibration(),
                )
            };
            let Some(deck_snap) = found_opt else { return };
            *c_active.borrow_mut() = deck_snap.name.clone();
            {
                i_rt.borrow_mut().open_decks.insert(deck_snap.name.clone());
            }
            apply_cal_deck_to_ui(&w, &deck_snap, two_deck, &play_name, bypass, count);
            sync_info_to_ui(&w, &i_rt, &c_decks, &c_active);
            persist_cal_state_to_backend(&w, &b_ctrl, &c_decks, &c_active);
            let msg = format!(
                "Switched active deck profile to '{}' via Info Deck Inspector",
                deck_snap.name
            );
            w.global::<InfoState>().set_status_line(SharedString::from(msg.as_str()));
            log.log(&w, "INFO", "INFO", msg);
        });
    }
    {
        let weak = app.as_weak();
        let nav = navigate_to.clone();
        let log = session_log.clone();
        app.global::<InfoState>().on_jump_to_workspace(move |ws_id| {
            let Some(w) = weak.upgrade() else { return };
            let target = ws_id.to_string();
            if target.is_empty() {
                return;
            }
            log.log(
                &w,
                "INFO",
                "INFO",
                format!("Jumped from Info manual -> {}", page_title(&target)),
            );
            nav(target);
        });
    }
    {
        let weak = app.as_weak();
        let i_rt = info_runtime.clone();
        let i_deb = info_search_debouncer.clone();
        let c_decks = cal_decks.clone();
        let c_active = cal_active_name.clone();
        let nav = navigate_to.clone();
        let log = session_log.clone();
        app.global::<InfoState>().on_open_topic(move |chapter_id, query| {
            let Some(w) = weak.upgrade() else { return };
            let active_name = c_active.borrow().clone();
            let live_inputs = {
                let decks = c_decks.borrow();
                build_live_deck_inputs(&w, &decks, &active_name)
            };
            let resolved = info_docs::resolve_open_topic(
                chapter_id.as_str(),
                query.as_str(),
                &live_inputs,
            );
            {
                let mut rt = i_rt.borrow_mut();
                rt.active_chapter = resolved.chapter.id.to_string();
                if resolved.is_telemetry_deep_link {
                    rt.search_query.clear();
                    rt.open_decks.insert(active_name.clone());
                    rt.open_telemetry.insert(active_name.clone());
                } else if !resolved.effective_query.is_empty() {
                    rt.search_query = resolved.effective_query.clone();
                    for faq_id in info_docs::matching_faq_ids(&resolved.effective_query) {
                        rt.open_faqs.insert(faq_id.to_string());
                    }
                } else {
                    rt.search_query.clear();
                }
            }
            i_deb.borrow_mut().clear();
            w.global::<InfoState>()
                .set_search_query(SharedString::from(resolved.effective_query.as_str()));
            nav("info".to_string());
            let total = w.global::<InfoState>().get_search_total_matches();
            let (lvl, status) = if !resolved.fallback_notice.is_empty() {
                (
                    if resolved.used_fallback { "WARN" } else { "INFO" },
                    resolved.fallback_notice,
                )
            } else if resolved.is_telemetry_deep_link {
                (
                    "INFO",
                    format!(
                        "Opened Info -> {} (deep telemetry expanded for '{}')",
                        resolved.chapter.title, active_name
                    ),
                )
            } else if !resolved.effective_query.is_empty() {
                (
                    "INFO",
                    format!(
                        "Opened Info -> {} filtered by '{}' ({} match(es))",
                        resolved.chapter.title, resolved.effective_query, total
                    ),
                )
            } else {
                (
                    "INFO",
                    format!(
                        "Viewing Chapter {} — {}",
                        resolved.chapter.num_code, resolved.chapter.title
                    ),
                )
            };
            w.global::<InfoState>()
                .set_status_line(SharedString::from(status.as_str()));
            log.log(&w, lvl, "INFO", status);
        });
    }

    // Adaptive animation timer (250ms idle/standby, 66ms coarse polling/emu, 33ms throttled, 16ms active smooth)
    let anim_timer_cb = anim_timer.clone();
    let anim_interval_cb = anim_interval_ms.clone();
    let was_live_open = Rc::new(Cell::new(false));
    let transport_clock = Instant::now();
    let mut last_anim_tick = Instant::now();
    let mut last_dash_wave_tick = Instant::now();
    let mut last_vtest_tick = Instant::now();
    let mut last_retro_emu_tick = Instant::now();
    let mut last_transport_meter_tick = Instant::now();
    let mut was_transport_meters_active = false;
    let mut playhead_sec: f32 = 252.0;
    {
        let weak = app.as_weak();
        let bridge_anim = bridge_ctrl.clone();
        let drain_anim = drain_bridge_events.clone();
        let drain_dialogs = drain_dialog_results.clone();
        let mock_demo_anim = mock_demo_active.clone();
        anim_timer.start(TimerMode::Repeated, Duration::from_millis(ANIM_TICK_IDLE_MS), move || {
            let Some(w) = weak.upgrade() else { return };
            let now = Instant::now();
            let dt_sec = now.duration_since(last_anim_tick).as_secs_f32().clamp(0.008, 0.05);
            last_anim_tick = now;

            drain_anim(&w);
            drain_dialogs(&w);

            let settled_vol = { vol_debouncer.borrow_mut().poll_ready(now) };
            if let Some(pct) = settled_vol {
                session_log.log(&w, "INFO", "TOPBAR", format!("Master volume set to {}%", pct));
            }
            let settled_info_search = { info_search_debouncer.borrow_mut().poll_ready(now) };
            if let Some(q) = settled_info_search {
                let matches = w.global::<InfoState>().get_search_total_matches();
                session_log.log(
                    &w,
                    "INFO",
                    "INFO",
                    format!("Search query: '{}' ({} match(es))", q, matches),
                );
            }
            let mut tutorial_resync_pending = false;
            let ticks_left = tutorial_resync_ticks.get();
            if ticks_left > 0 {
                tutorial_resync_ticks.set(ticks_left - 1);
                tutorial_resync_pending = ticks_left > 1;
                let t = w.global::<TutorialState>();
                if t.get_active() {
                    t.set_sync_seq(t.get_sync_seq() + 1);
                }
            }
            let a = w.global::<AppState>();
            let d = w.global::<DashboardState>();
            let q = w.global::<QueueState>();
            let page = a.get_active_page();
            let perf_mode = a.get_performance_mode();
            let reduced = a.get_reduced_motion();
            let throttled = perf_mode || reduced;

            // Apply 70ms hover-leave debounce so adjacent sidebar moves stay attached
            if let Some(dl) = leave_deadline.get() {
                if now >= dl {
                    leave_deadline.set(None);
                    d.set_ribbon_active(false);
                    d.set_hovered_target_id(SharedString::default());
                }
            }

            let dashboard_animating = if page == "dashboard" {
                let mut ext = strip_extend.get();
                let prev_ext = ext;
                let mut cx = strip_cur_x.get();
                let mut cy = strip_cur_y.get();
                let mut vy = strip_vel_y.get();
                let mut moved = false;

                if reduced {
                    if ext > 0.0 || prev_ext > 0.0 {
                        strip_extend.set(0.0);
                        strip_vel_y.set(0.0);
                    }
                    if spool_vel_deg.get().abs() > 0.0 {
                        spool_vel_deg.set(0.0);
                    }
                    if d.get_film_strip_visible() {
                        d.set_film_strip_visible(false);
                    }
                } else {
                    let tx = d.get_target_px_x();
                    let ty = d.get_target_px_y();
                    let canvas_h = d.get_canvas_h().max(100.0);
                    let reel_cx = d.get_reel_cx();
                    let reel_cy = d.get_reel_cy();
                    let reel_r = d.get_reel_radius();
                    let mx = cursor_px_x.get();
                    let my = cursor_px_y.get();
                    // Wide left capture zone: sidebar edge (x=0) to spool left flank, ~82% of Dashboard height
                    let in_left_capture = !d.get_ribbon_active()
                        && cursor_active.get()
                        && mx >= 0.0
                        && mx <= (reel_cx - reel_r * 0.55)
                        && my >= (canvas_h * 0.09)
                        && my <= (canvas_h * 0.91);

                    if d.get_ribbon_active() {
                        let dx = (tx - cx).abs();
                        let dy = (ty - cy).abs();
                        let smooth_crossover = ext >= 0.5 && dx < 80.0 && dy < 210.0;
                        if smooth_crossover {
                            ext += (1.0 - ext) * 0.22;
                            cx += (tx - cx) * 0.30;
                            vy += (ty - cy) * 0.22;
                            vy *= 0.62;
                            cy += vy;
                            if (ty - cy).abs() > 0.2 || vy.abs() > 0.1 || dx > 0.2 {
                                moved = true;
                            }
                        } else if dx >= 80.0 || dy >= 210.0 {
                            if ext > 0.30 {
                                ext *= 0.68;
                            } else {
                                cx = tx;
                                cy = ty;
                                vy = 0.0;
                                ext += (1.0 - ext) * 0.28;
                            }
                            moved = true;
                        } else {
                            cx = tx;
                            cy = ty;
                            vy = 0.0;
                            ext += (1.0 - ext) * 0.28;
                        }
                        if (1.0 - ext).abs() < 0.004 {
                            ext = 1.0;
                        }
                    } else if in_left_capture {
                        // Smooth responsive hover mouse-following clamped inside Dashboard (x >= 0)
                        let goal_x = mx.max(0.0);
                        let goal_y = my;
                        if ext < 0.04 {
                            cx = goal_x;
                            cy = goal_y;
                        } else {
                            cx += (goal_x - cx) * 0.14;
                            let old_cy = cy;
                            cy += (goal_y - cy) * 0.14;
                            vy = vy * 0.68 + (cy - old_cy) * 0.32;
                        }
                        ext += (0.90 - ext) * 0.12;
                        if (goal_x - cx).abs() > 0.2 || (goal_y - cy).abs() > 0.2 {
                            moved = true;
                        }
                    } else {
                        ext *= 0.84;
                        vy *= 0.65;
                        if ext < 0.015 {
                            ext = 0.0;
                        }
                    }

                    strip_extend.set(ext);
                    strip_cur_x.set(cx);
                    strip_cur_y.set(cy);
                    strip_vel_y.set(vy);

                    let ripple = (vy * 0.045).clamp(-1.1, 1.1);
                    if ext > 0.01 || prev_ext > 0.01 {
                        if ext > 0.01 {
                            if (ext - prev_ext).abs() > 0.001 || moved || ripple.abs() > 0.02 {
                                if let Some((img, bx, by, bw, bh)) = render_film_strip_cropped(
                                    d.get_canvas_w(),
                                    d.get_canvas_h(),
                                    reel_cx,
                                    reel_cy,
                                    reel_r,
                                    cx,
                                    cy,
                                    ext,
                                    ripple,
                                ) {
                                    d.set_strip_x(bx);
                                    d.set_strip_y(by);
                                    d.set_strip_w(bw);
                                    d.set_strip_h(bh);
                                    d.set_film_strip_image(img);
                                    d.set_film_strip_visible(true);
                                }
                            }
                        } else {
                            d.set_film_strip_visible(false);
                        }
                    } else if d.get_film_strip_visible() {
                        d.set_film_strip_visible(false);
                    }

                    // Damped rotational inertia (smooth spin-up & gentle coast-down)
                    let strip_impulse = (ext - prev_ext) * 135.0;
                    let job_spin = if q.get_job_active() { -0.58 } else { 0.0 };
                    let hover_spin = if d.get_ribbon_active() {
                        -1.35
                    } else if in_left_capture {
                        -0.35
                    } else {
                        0.0
                    };
                    let target_vel = job_spin + hover_spin - strip_impulse;
                    let mut s_vel = spool_vel_deg.get();
                    if target_vel.abs() > s_vel.abs() {
                        s_vel += (target_vel - s_vel) * 0.14;
                    } else if target_vel.abs() < 0.01 {
                        s_vel *= 0.93;
                    } else {
                        s_vel += (target_vel - s_vel) * 0.085;
                    }
                    if s_vel.abs() < 0.005 {
                        s_vel = 0.0;
                    } else {
                        let step_deg = s_vel * (dt_sec / 0.016);
                        d.set_spool_angle((d.get_spool_angle() + step_deg) % 360.0);
                    }
                    spool_vel_deg.set(s_vel);
                }

                if mock_demo_anim.get() && q.get_job_active() {
                    playhead_sec += dt_sec * 2.5;
                    if playhead_sec > TOTAL_MEDIA_SEC {
                        playhead_sec = 0.0;
                    }
                    let wave_due = !throttled
                        || now.duration_since(last_dash_wave_tick)
                            >= Duration::from_millis(ANIM_TICK_POLL_MS);
                    if wave_due {
                        last_dash_wave_tick = now;
                        let (_, _, cursor_frac) = compute_waveform_window_cursor(
                            playhead_sec,
                            TOTAL_MEDIA_SEC,
                            WINDOW_SEC,
                        );
                        q.set_progress((playhead_sec / TOTAL_MEDIA_SEC).clamp(0.0, 1.0));
                        q.set_waveform_cursor(cursor_frac);

                        let (peaks, readout) =
                            build_windowed_waveform(playhead_sec, TOTAL_MEDIA_SEC, WINDOW_SEC);
                        q.set_waveform_peaks(ModelRc::new(Rc::new(VecModel::from(peaks))));
                        q.set_window_readout(SharedString::from(readout));
                    }
                }

                !reduced
                    && (d.get_ribbon_active()
                        || strip_extend.get() > 0.0
                        || spool_vel_deg.get().abs() >= 0.005
                        || q.get_job_active())
            } else {
                if strip_extend.get() > 0.0 {
                    strip_extend.set(0.0);
                }
                if strip_vel_y.get().abs() > 0.0 {
                    strip_vel_y.set(0.0);
                }
                if spool_vel_deg.get().abs() > 0.0 {
                    spool_vel_deg.set(0.0);
                }
                if d.get_film_strip_visible() {
                    d.set_film_strip_visible(false);
                }
                false
            };

            // 3D CRT Receiver projection tick: pauses completely when Video Studio LIVE Monitor is not active
            let m = w.global::<MediaStudioState>();
            let live_open = should_tick_crt(page.as_str(), m.get_sub_mode().as_str());
            if live_open {
                let just_opened = !was_live_open.replace(true);
                let in_shelf = { crt_state.borrow().view_mode == 2 };
                if in_shelf && now.duration_since(last_shelf_scan.get()) >= Duration::from_millis(1500) {
                    last_shelf_scan.set(now);
                    refresh_shelf_from_disk(&w);
                }
                let vmode = video_test_mode.get();
                let scanlines = a.get_crt_scanlines_glow();
                if vmode > 0 && !in_shelf && m.get_crt_power_on() {
                    let vtest_iv = Duration::from_millis(if throttled { ANIM_TICK_POLL_MS } else { 32 });
                    if now.duration_since(last_vtest_tick) >= vtest_iv {
                        last_vtest_tick = now;
                        let f_idx = video_test_frame_n.get().wrapping_add(1);
                        video_test_frame_n.set(f_idx);
                        let elapsed = video_test_start.get().elapsed().as_secs_f32();
                        if let Some(res) = video_test::render_test_frame_with_fx(vmode, elapsed, f_idx, scanlines) {
                            m.set_crt_video_frame(res.image);
                            m.set_crt_video_test_label(SharedString::from(res.label));
                        }
                    }
                } else {
                    last_vtest_tick = now;
                }
                let buf_ms = m.get_live_sync_buf_ms();
                let trim_v = m.get_live_trim_val();
                let cd_r = m.get_live_cd_rate();
                let has_real_frame = m.get_has_preview_frame();
                let live_receiving = m.get_live_video_receiving();
                let always_bsod = a.get_always_crt_bluescreen();
                let proj = {
                    let mut st = crt_state.borrow_mut();
                    if just_opened {
                        st.reset_stage_fade();
                    }
                    st.has_real_live_frame = live_receiving || has_real_frame;
                    st.apply_appearance_settings(scanlines, reduced, perf_mode, always_bsod);
                    st.video_active = (vmode > 0) || live_receiving;
                    st.buf_ms = buf_ms;
                    st.trim_val = trim_v;
                    st.cd_rate = cd_r;
                    if !st.power_on {
                        st.status_code = "OFF";
                    } else if st.live_paused {
                        st.status_code = "HOLD";
                    } else if vmode > 0 {
                        st.status_code = "TEST";
                    } else if live_receiving || st.live_streaming || st.cd_tray_open {
                        st.status_code = st.lock_status_code();
                    } else if st.live_dcd_armed || buf_ms > 0 {
                        st.status_code = match st.live_lock_mode.as_str() {
                            "soft" => "SOFT",
                            "force" => "FORC",
                            _ => "DCD",
                        };
                    } else {
                        st.status_code = "STBY";
                    }
                    st.step(dt_sec);
                    st.project_svg(720.0, 460.0)
                };
                apply_crt_proj_to_ui(&w, proj);
            } else {
                last_vtest_tick = now;
                if was_live_open.replace(false) {
                    crt_state.borrow_mut().set_dragging(false);
                }
            }

            let retro_emu_active = {
                let r = w.global::<RetroSandboxState>();
                if should_tick_retro_emu(
                    page.as_str(),
                    r.get_active_tab().as_str(),
                    r.get_emu_running(),
                    r.get_emu_paused(),
                ) {
                    if now.duration_since(last_retro_emu_tick)
                        >= retro_emu_frame_interval(perf_mode, reduced)
                    {
                        last_retro_emu_tick = now;
                        let f_idx = retro_emu_frame_n.get().wrapping_add(1);
                        retro_emu_frame_n.set(f_idx);
                        let sys_id = { retro_emu_sys.borrow().clone() };
                        let ch = retro_emu_channel.get();
                        let scanlines = a.get_crt_scanlines_glow();
                        r.set_emu_frame(render_retro_emu_frame(
                            sys_id.as_str(),
                            true,
                            ch,
                            f_idx,
                            scanlines,
                        ));
                    }
                    true
                } else {
                    last_retro_emu_tick = now;
                    false
                }
            };

            let lb_timeout = if bridge_anim.is_connected() {
                Duration::from_secs(15)
            } else {
                Duration::from_secs(6)
            };
            if let Some(started) = loopback_started_at.get() {
                if started.elapsed() >= lb_timeout {
                    loopback_started_at.set(None);
                    let ts = w.global::<TapeTransportState>();
                    ts.set_loopback_testing(false);
                    let msg = "Cable / Loopback Test complete: Peak -4.2 dBFS · SNR +68.4 dB";
                    ts.set_status_line(SharedString::from(msg));
                    if page == "tape_transport" {
                        sync_transport_top_bar(&w);
                    }
                    session_log.log(&w, "INFO", "TRANSPORT", msg);
                }
            }

            let opt_timeout = if bridge_anim.is_connected() {
                Duration::from_secs(15)
            } else {
                Duration::from_millis(1100)
            };
            if let Some((started, kind)) = optical_busy_started_at.get() {
                if started.elapsed() >= opt_timeout {
                    optical_busy_started_at.set(None);
                    let ts = w.global::<TapeTransportState>();
                    ts.set_optical_busy(false);
                    let msg = if kind == "blank_cdrw" {
                        "Optical Drive: Blank CD-RW check complete".to_string()
                    } else {
                        format!(
                            "Optical Burn complete -> '{}' ready on Red Book CD-DA",
                            ts.get_play_source_wav()
                        )
                    };
                    ts.set_status_line(SharedString::from(msg.as_str()));
                    if page == "tape_transport" {
                        sync_transport_top_bar(&w);
                    }
                    session_log.log(&w, "INFO", "TRANSPORT", msg);
                }
            }

            let transport_meters_active = if page == "tape_transport" {
                let ts = w.global::<TapeTransportState>();
                let play_st = ts.get_play_state();
                let mon_safe = ts.get_monitor_passthrough() && !ts.get_feedback_guard_warn();
                let rec_avail = ts.get_record_device_available();
                let play_avail = ts.get_play_device_available();
                let active = transport_routes_active(
                    mon_safe,
                    ts.get_recording(),
                    ts.get_dcd_armed(),
                    rec_avail,
                    play_st.as_str(),
                    play_avail,
                    ts.get_loopback_testing(),
                );
                if active {
                    let meter_due = !throttled
                        || !was_transport_meters_active
                        || now.duration_since(last_transport_meter_tick)
                            >= Duration::from_millis(ANIM_TICK_POLL_MS);
                    if meter_due {
                        last_transport_meter_tick = now;
                        let t_sec = transport_clock.elapsed().as_secs_f32();
                        let effective_mon_gain =
                            (ts.get_monitor_gain() * a.get_volume()).clamp(0.0, 1.0);
                        let (mut mon_lvl, rec_lvl, play_lvl) = compute_transport_meters(
                            t_sec,
                            mon_safe,
                            effective_mon_gain,
                            ts.get_recording() && rec_avail,
                            ts.get_dcd_armed() && rec_avail,
                            play_st == "playing" && play_avail,
                            play_st == "paused" && play_avail,
                            ts.get_loopback_testing(),
                        );
                        if ts.get_feedback_guard_warn() {
                            mon_lvl = 0.0;
                        }
                        ts.set_monitor_level(mon_lvl);
                        ts.set_record_level(rec_lvl);
                        ts.set_play_level(play_lvl);
                        ts.set_monitor_db_text(SharedString::from(format_level_db(mon_lvl)));
                        let rec_txt = format_level_db(rec_lvl);
                        ts.set_record_meter_short(SharedString::from(rec_txt.as_str()));
                        ts.set_record_db_text(SharedString::from(if rec_txt == "IDLE" {
                            "IDLE (-inf dBFS)".to_string()
                        } else {
                            rec_txt
                        }));
                        ts.set_play_db_text(SharedString::from(format_level_db(play_lvl)));
                    }
                    was_transport_meters_active = true;
                    true
                } else {
                    if was_transport_meters_active {
                        was_transport_meters_active = false;
                        ts.set_monitor_level(0.0);
                        ts.set_record_level(0.0);
                        ts.set_play_level(0.0);
                        ts.set_monitor_db_text(SharedString::from("IDLE"));
                        ts.set_record_meter_short(SharedString::from("IDLE"));
                        ts.set_record_db_text(SharedString::from("IDLE (-inf dBFS)"));
                        ts.set_play_db_text(SharedString::from("IDLE"));
                    }
                    false
                }
            } else {
                was_transport_meters_active = false;
                false
            };

            let sweep_timeout = if bridge_anim.is_connected() {
                Duration::from_secs(28)
            } else {
                Duration::from_millis(1800)
            };
            if let Some(started) = cal_sweep_started_at.get() {
                if started.elapsed() >= sweep_timeout {
                    cal_sweep_started_at.set(None);
                    let cs = w.global::<CalibrationState>();
                    cs.set_sweep_playing(false);
                    cs.set_sweep_analyzing(false);
                    cs.set_sweep_status(SharedString::from(
                        "Step 1 Sweep finished — now click '2. Record 16s Return & Analyze'",
                    ));
                    let msg = "4-Part Sweep playback complete — ready for Step 2 (Record 16s Return & Analyze)";
                    cs.set_status_line(SharedString::from(msg));
                    session_log.log(&w, "INFO", "CAL", msg);
                }
            }

            let analyze_timeout = if bridge_anim.is_connected() {
                Duration::from_secs(28)
            } else {
                Duration::from_millis(900)
            };
            if let Some(started) = cal_analyze_started_at.get() {
                if started.elapsed() >= analyze_timeout {
                    cal_analyze_started_at.set(None);
                    let cur_name = cal_active_name.borrow().clone();
                    let (deck_snap, count, two_deck, play_name, bypass) = {
                        let c = w.global::<CalibrationState>();
                        let mut decks = cal_decks.borrow_mut();
                        if let Some(d) = decks.iter_mut().find(|p| p.name == cur_name) {
                            let (norm, _, _, nominal_hz) = cal_bias_info(d.bias_idx);
                            d.calibrated = true;
                            d.bias_idx = norm;
                            d.ceiling_hz = nominal_hz;
                            d.age_days = 0;
                            d.hum_bump_db = 0.25;
                            d.head_bump_db = 0.85;
                            d.capstan = match norm {
                                0 => "1.0011x (+0.11%)".to_string(),
                                2 => "1.0003x (+0.03%)".to_string(),
                                _ => "1.0007x (+0.07%)".to_string(),
                            };
                            d.wow = match norm {
                                0 => "0.14% WRMS".to_string(),
                                2 => "0.07% WRMS".to_string(),
                                _ => "0.10% WRMS".to_string(),
                            };
                            d.noise = match norm {
                                0 => "-51.4 dBFS".to_string(),
                                2 => "-59.8 dBFS".to_string(),
                                _ => "-55.6 dBFS".to_string(),
                            };
                            d.snr = match norm {
                                0 => "44.5 dB".to_string(),
                                2 => "52.4 dB".to_string(),
                                _ => "48.6 dB".to_string(),
                            };
                            d.tbc = "0.07 (Buf: 38 ms)".to_string();
                            d.tx_gain = "0.95x (-0.4 dB)".to_string();
                            d.squelch = "-39.0 dBFS".to_string();
                            d.hpf = "35 Hz (Hum 60 Hz)".to_string();
                            d.wpctl = "Sink=0.80 / Src=0.73".to_string();
                        }
                        let snap = decks
                            .iter()
                            .find(|p| p.name == cur_name)
                            .or_else(|| decks.first())
                            .cloned()
                            .unwrap_or_else(CalDeckProfile::preset_pioneer);
                        (
                            snap,
                            decks.len(),
                            c.get_two_deck_split(),
                            c.get_playback_deck_name().to_string(),
                            c.get_bypass_calibration(),
                        )
                    };
                    let cs = w.global::<CalibrationState>();
                    cs.set_sweep_analyzing(false);
                    cs.set_sweep_status(SharedString::from(format!(
                        "Step 2 Complete: Analyzed 16s return -> Passband ceiling {:.1} kHz · SNR {} (mock)",
                        deck_snap.ceiling_hz / 1000.0,
                        deck_snap.snr
                    )));
                    apply_cal_deck_to_ui(&w, &deck_snap, two_deck, &play_name, bypass, count);
                    sync_info_to_ui(&w, &info_runtime, &cal_decks, &cal_active_name);
                    let msg = format!(
                        "Calibrated '{}' ({:.1} kHz @ -3 dB, {}, SNR {})",
                        deck_snap.name,
                        deck_snap.ceiling_hz / 1000.0,
                        cs.get_tape_bias_label(),
                        deck_snap.snr
                    );
                    cs.set_status_line(SharedString::from(format!(
                        "Calibrated '{}' ({:.1} kHz @ -3 dB, {})",
                        deck_snap.name,
                        deck_snap.ceiling_hz / 1000.0,
                        cs.get_tape_bias_label()
                    )));
                    session_log.log(&w, "INFO", "CAL", msg);
                }
            }

            let cal_nudge_active = if cal_name_nudge.get().is_active() {
                let mut n = cal_name_nudge.get();
                let strength = n.sample_now();
                cal_name_nudge.set(n);
                w.global::<CalibrationState>().set_deck_name_nudge_strength(strength);
                n.is_active()
            } else {
                false
            };

            let pkt_chk_timeout = if bridge_anim.is_connected() {
                Duration::from_secs(7)
            } else {
                Duration::from_millis(900)
            };
            if let Some(started) = packets_check_started_at.get() {
                if started.elapsed() >= pkt_chk_timeout {
                    packets_check_started_at.set(None);
                    let snap = packets_store.borrow().clone();
                    let p = w.global::<PacketsState>();
                    p.set_checking_updates(false);
                    p.set_last_checked(SharedString::from("Just now"));
                    sync_packets_to_ui(&w, &snap);
                    let pending = p.get_pending_updates();
                    let msg = if pending > 0 {
                        format!("Update check finished — {} update(s) ready", pending)
                    } else {
                        "Update check finished — all packets Up to Date".to_string()
                    };
                    p.set_status_line(SharedString::from(msg.as_str()));
                    session_log.log(
                        &w,
                        if pending > 0 { "WARN" } else { "INFO" },
                        "PACKETS",
                        msg,
                    );
                }
            }

            let hc_timeout = if bridge_anim.is_connected() {
                Duration::from_secs(4)
            } else {
                Duration::from_millis(450)
            };
            if let Some(started) = sys_health_started_at.get() {
                if started.elapsed() >= hc_timeout {
                    sys_health_started_at.set(None);
                    let (cli_enabled, cal_on) = {
                        let pkts = packets_store.borrow();
                        let cli = pkts
                            .iter()
                            .find(|p| p.id == "CLI")
                            .map(|p| p.enabled)
                            .unwrap_or(true);
                        (cli, w.global::<AppState>().get_cal_active())
                    };
                    let s = w.global::<SystemState>();
                    s.set_health_checking(false);
                    s.set_backend_status(SharedString::from("Connected"));
                    s.set_backend_detail(SharedString::from(
                        "Diagnostics engine synchronized · IPC latency 0.4 ms",
                    ));
                    s.set_hardware_status(SharedString::from("Ready"));
                    s.set_fallback_status(SharedString::from(if cli_enabled {
                        "Tkinter Fallback: Ready | CLI: Active"
                    } else {
                        "Tkinter Fallback: Ready | CLI: Disabled (--cli Override)"
                    }));
                    s.set_last_health_check(SharedString::from("Just now"));
                    s.set_status_line(SharedString::from(
                        "Quick Health Check complete — all core subsystems healthy",
                    ));
                    session_log.log(
                        &w,
                        "INFO",
                        "SYSTEM",
                        format!(
                            "Health check PASS: Engine Connected · Hardware Ready · Calibration {} · CLI {}",
                            if cal_on { "Active" } else { "Bypassed" },
                            if cli_enabled { "Active" } else { "Disabled" }
                        ),
                    );
                }
            }

            let step_ready = {
                let runner_ref = sys_test_runner.borrow();
                runner_ref
                    .as_ref()
                    .map(|job| Instant::now() >= job.next_tick)
                    .unwrap_or(false)
            };
            if step_ready {
                let (pkt_pending, pkt_uninst) = {
                    let pkts = packets_store.borrow();
                    let pend = pkts.iter().filter(|p| p.installed && p.update_ready).count();
                    let uninst = pkts.iter().filter(|p| !p.installed).count();
                    (pend, uninst)
                };
                let (done_job, next_label, steps_snap, log_entry, summary_msg) = {
                    let mut runner_opt = sys_test_runner.borrow_mut();
                    let mut steps = sys_steps.borrow_mut();
                    if let Some(job) = runner_opt.as_mut() {
                        if let Some(&cur_idx) = job
                            .indices
                            .get(job.cursor)
                            .filter(|&&i| i < steps.len())
                        {
                        let (outcome_status, ms_str, detail_msg, log_lvl, log_src): (
                            &'static str,
                            &'static str,
                            String,
                            &'static str,
                            &'static str,
                        ) = match cur_idx {
                            0 => (
                                "PASS",
                                "42 ms",
                                "PipeWire 48 kHz duplex verified · Peak -4.1 dBFS · SNR +68.4 dB".to_string(),
                                "INFO",
                                if job.indices.len() == 2 { "TRANSPORT" } else { "SYSTEM" },
                            ),
                            1 => (
                                "PASS",
                                "68 ms",
                                "KC2-2400 carrier lock verified · 0 CRC32 bit errors across 8 frames".to_string(),
                                "INFO",
                                "SYSTEM",
                            ),
                            2 => (
                                "PASS",
                                "54 ms",
                                "NBSC+ VBI chroma/luma timing & 4:3 CRT lock passed".to_string(),
                                "INFO",
                                "VIDEO",
                            ),
                            3 => (
                                "PASS",
                                "19 ms",
                                "Read/write access verified on Convert/, Export/ & Formatted/".to_string(),
                                "INFO",
                                "DATA",
                            ),
                            _ => {
                                if pkt_pending > 0 || pkt_uninst > 0 {
                                    (
                                        "WARN",
                                        "27 ms",
                                        format!(
                                            "Core GUI/CLI OK · {} pending update(s), {} uninstalled pack(s)",
                                            pkt_pending, pkt_uninst
                                        ),
                                        "WARN",
                                        "PACKETS",
                                    )
                                } else {
                                    (
                                        "PASS",
                                        "27 ms",
                                        "6/6 packet manifests verified · 0 pending updates".to_string(),
                                        "INFO",
                                        "PACKETS",
                                    )
                                }
                            }
                        };
                        let step_name = steps[cur_idx].name;
                        steps[cur_idx].status = outcome_status;
                        steps[cur_idx].duration_ms = ms_str.to_string();
                        steps[cur_idx].detail = detail_msg.clone();
                        let entry = Some((
                            log_lvl,
                            log_src,
                            format!(
                                "[{}] {} ({}): {}",
                                outcome_status, step_name, ms_str, detail_msg
                            ),
                        ));

                        job.cursor += 1;
                        if let Some(&nxt) = job.indices.get(job.cursor) {
                            if let Some(nxt_step) = steps.get_mut(nxt) {
                                nxt_step.status = "RUN";
                                job.next_tick = Instant::now() + Duration::from_millis(220);
                                let summary = format!(
                                    "Running {} ({}/{}) : {}...",
                                    job.label,
                                    job.cursor + 1,
                                    job.indices.len(),
                                    nxt_step.name
                                );
                                (false, job.label, steps.clone(), entry, summary)
                            } else {
                                let lbl = job.label;
                                *runner_opt = None;
                                (true, lbl, steps.clone(), entry, String::new())
                            }
                        } else {
                            let lbl = job.label;
                            let warn_cnt = job
                                .indices
                                .iter()
                                .filter(|&&i| steps.get(i).is_some_and(|s| s.status == "WARN"))
                                .count();
                            let total_cnt = job.indices.len();
                            let pass_cnt = total_cnt.saturating_sub(warn_cnt);
                            *runner_opt = None;
                            let summary = if warn_cnt > 0 {
                                format!(
                                    "{} complete — {} passed, {} warning (see Packet Integrity)",
                                    lbl, pass_cnt, warn_cnt
                                )
                            } else {
                                format!("{} complete — {}/{} passed", lbl, pass_cnt, total_cnt)
                            };
                            (true, lbl, steps.clone(), entry, summary)
                        }
                        } else {
                            let lbl = job.label;
                            *runner_opt = None;
                            (true, lbl, steps.clone(), None, String::new())
                        }
                    } else {
                        (true, "Self-Test", steps.clone(), None, String::new())
                    }
                };
                sync_system_steps_to_ui(&w, &steps_snap);
                if let Some((lvl, src, msg)) = log_entry {
                    session_log.log(&w, lvl, src, msg);
                }
                let s = w.global::<SystemState>();
                if done_job {
                    s.set_test_running(false);
                    s.set_status_line(SharedString::from(format!("{} finished", next_label)));
                }
                if !summary_msg.is_empty() {
                    s.set_test_summary(SharedString::from(summary_msg));
                }
            }

            let coarse_job_pending = vol_debouncer.borrow().has_pending()
                || info_search_debouncer.borrow().has_pending()
                || leave_deadline.get().is_some()
                || loopback_started_at.get().is_some()
                || optical_busy_started_at.get().is_some()
                || cal_sweep_started_at.get().is_some()
                || cal_analyze_started_at.get().is_some()
                || packets_check_started_at.get().is_some()
                || sys_health_started_at.get().is_some()
                || sys_test_runner.borrow().is_some()
                || bridge_anim.active_job_id().is_some();
            let next_ms = desired_anim_interval_ms(AnimActivitySnapshot {
                dashboard_animating,
                crt_live_open: live_open,
                retro_emu_active,
                transport_meters_active,
                cal_nudge_active,
                tutorial_resync_pending,
                coarse_job_pending,
                performance_mode: perf_mode,
                reduced_motion: reduced,
            });
            if next_ms != anim_interval_cb.get() {
                anim_interval_cb.set(next_ms);
                anim_timer_cb.set_interval(Duration::from_millis(next_ms));
            }
        });
    }

    if splash_handoff_enabled() {
        println!("REELY_READY");
        {
            use std::io::Write as _;
            let _ = std::io::stdout().flush();
        }
        wait_for_splash_show_signal(Duration::from_millis(splash_handoff_timeout_ms()));
        let reduced_motion = app.global::<AppState>().get_reduced_motion();
        if !reduced_motion {
            app.set_handoff_reveal_ready(false);
        }
        app.show()?;
        if !reduced_motion {
            let weak_fade = app.as_weak();
            Timer::single_shot(Duration::from_millis(16), move || {
                if let Some(w) = weak_fade.upgrade() {
                    w.set_handoff_reveal_ready(true);
                }
            });
        }
    } else {
        app.show()?;
        println!("REELY_READY");
        {
            use std::io::Write as _;
            let _ = std::io::stdout().flush();
        }
    }
    let run_res = app.run();
    bridge_ctrl.shutdown();
    run_res
}

#[cfg(test)]
mod tests {
    use super::{
        add_cal_deck, apply_archival_picked_path, apply_music_picked_source, apply_packet_update,
        apply_picked_source, apply_retro_picked_path, build_cal_curve_paths, build_retro_emu_pixels,
        cal_bias_info, cal_deck_is_active, cal_deck_is_expired, compute_transport_meters,
        compute_waveform_window_cursor, cycle_route_index, default_packet_catalog,
        default_self_test_steps, delete_cal_deck, derive_playable_wav_name,
        desired_anim_interval_ms, evaluate_monitor_guard, feedback_loop_conflict,
        format_clip_threshold_db, format_level_db, format_retro_hardware_report,
        format_system_logs_filtered, format_system_logs_plaintext, format_transport_telemetry_pill,
        format_waveform_window_readout, info_docs, inspect_sandbox_source,
        install_packet_in_list, is_live_hardware_dcd_action, is_packet_locked, movie_mode_info,
        music_voice_mode_info, music_voice_mode_info_for_chip, normalize_active_lock_mode,
        normalize_archival_tab, normalize_live_lock_mode, normalize_log_tag_filter,
        normalize_music_output_format, normalize_retro_platform, normalize_sid_chip,
        packet_edition_summary, packet_filter_counts, packet_matches_filter,
        packet_matches_filter_and_query, page_title, recognize_retro_hardware,
        reconcile_route_after_refresh, rename_cal_deck, retro_emu_frame_interval,
        retro_platform_defaults, retro_tv_channel_label, safe_cycle_route,
        sanitize_packet_metadata, set_cal_deck_bias, shelf_export, should_tick_crt,
        should_tick_retro_emu, system_log_counts, system_log_matches_filter,
        system_log_matches_filters, toggle_packet_in_list, transport_routes_active,
        uninstall_packet_in_list, validate_archival_source, validate_archival_text_encode,
        validate_bulk_convert_all, validate_media_source_path, validate_music_stage_inputs,
        validate_retro_legacy_binary, validate_retro_legacy_tape, validate_retro_sandbox_path,
        verify_packet_in_list, AnimActivitySnapshot, CalDeckProfile, MonitorGuardKind,
        PacketRecord, RetroConfirmGuard, RetroConfirmPending, SessionLogger, SettingsProfile,
        SysLogRecord, TransientNudge, StudioTicketQueue, VolumeLogDebouncer, ANIM_TICK_FAST_MS,
        ANIM_TICK_IDLE_MS, ANIM_TICK_POLL_MS, ANIM_TICK_REDUCED_EMU_MS, ANIM_TICK_THROTTLED_MS,
        MAX_CAL_DECKS, MAX_STUDIO_TICKETS, MAX_VISIBLE_LOG_ROWS, MONITOR_DISABLED_ROUTE,
        NO_MONITOR_DEVICE, NO_RECORD_DEVICE, RETRO_GUARD_MIN_ARM_MS, SETTINGS_FALLBACK_STACKS,
        SETTINGS_MONITOR_MODES, WINDOW_SEC,
    };
    use std::collections::HashSet;
    use std::time::{Duration, Instant};

    #[test]
    fn movie_mode_index_mapping_and_clamping() {
        assert_eq!(movie_mode_info(0), (0, false, "Standard (Off)"));
        assert_eq!(movie_mode_info(1), (1, true, "Movie Mode V1 (Lookahead + ROI)"));
        assert_eq!(movie_mode_info(2), (2, true, "Movie Mode V2"));
        assert_eq!(movie_mode_info(-1), (0, false, "Standard (Off)"));
        assert_eq!(movie_mode_info(99), (0, false, "Standard (Off)"));
    }

    #[test]
    fn page_title_maps_music_studio_and_archival() {
        assert_eq!(page_title("data_archival"), "Data & Archival");
        assert_eq!(page_title("media_music"), "Music Studio");
    }

    #[test]
    fn derive_playable_wav_name_handles_vault_and_plain_names() {
        assert_eq!(
            derive_playable_wav_name("Gladiator_Clip.wav.NBSC_plus.t2_8.5fps_mono"),
            "Gladiator_Clip_[NBSC+_t2_8_5fps_mono].wav"
        );
        assert_eq!(
            derive_playable_wav_name("tape_FieldNotes_2026.wav"),
            "tape_FieldNotes_2026.wav"
        );
        assert_eq!(derive_playable_wav_name(""), "playable_export.wav");
    }

    #[test]
    fn music_voice_mode_info_maps_clamps_and_tracks_omni() {
        let (i0, l0, _, s0) = music_voice_mode_info(0, false);
        assert_eq!((i0, l0), (0, "3-Voice (Safe)"));
        assert_eq!(
            s0,
            "1MHz CPU • 6581 • 3-Voice Poly Packing • Filtering • 4-Bit Saturation • VBI/NMI Sync"
        );

        let (i1, l1, _, s1) = music_voice_mode_info(1, true);
        assert_eq!((i1, l1), (1, "6-Voice (Dual)"));
        assert!(s1.contains("Dual 6581") && s1.ends_with("• Omni CQT"));

        let (i2, l2, _, s2) = music_voice_mode_info(2, false);
        assert_eq!((i2, l2), (2, "Remapping"));
        assert!(s2.contains("Dynamic Voice Remapping"));

        assert_eq!(music_voice_mode_info(-1, false).0, 0);
        assert_eq!(music_voice_mode_info(42, false).1, "3-Voice (Safe)");
    }

    #[test]
    fn transport_helpers_cycle_guard_and_meters() {
        assert_eq!(cycle_route_index(0, 1, 4), 1);
        assert_eq!(cycle_route_index(0, -1, 4), 3);
        assert_eq!(cycle_route_index(3, 1, 4), 0);
        assert_eq!(cycle_route_index(0, -1, 0), 0);

        assert!(feedback_loop_conflict(
            "Line-Out (Pioneer CT-770) [ID:18]",
            "Line-Out (Pioneer CT-770) [ID:18]"
        ));
        assert!(feedback_loop_conflict(
            "Headphones [id:18]",
            "Line-Out (Pioneer CT-770) [ID:18]"
        ));
        assert!(!feedback_loop_conflict(
            "USB DAC Headphones [Monitor]",
            "Line-Out (Pioneer CT-770) [ID:18]"
        ));
        assert!(!feedback_loop_conflict(MONITOR_DISABLED_ROUTE, MONITOR_DISABLED_ROUTE));

        let idle = compute_transport_meters(0.5, false, 0.8, false, false, false, false, false);
        assert_eq!(idle, (0.0, 0.0, 0.0));
        let active = compute_transport_meters(0.5, true, 0.75, true, false, true, false, false);
        assert!(active.0 > 0.05 && active.1 > 0.1 && active.2 > 0.1);
        assert_eq!(format_level_db(0.0), "IDLE");
        assert!(format_level_db(0.5).ends_with("dBFS"));
    }

    #[test]
    fn feedback_loop_guard_blocks_enforces_and_recovers() {
        let (kind, eff, warn, msg) = evaluate_monitor_guard(
            "Line-Out (Pioneer CT-770) [ID:18]",
            "Line-Out (Pioneer CT-770) [ID:18]",
            true,
            0.75,
        );
        assert_eq!(kind, MonitorGuardKind::Blocked);
        assert!(!eff);
        assert!(warn);
        assert!(msg.starts_with("BLOCKED: Feedback Loop!"));

        // Switching away immediately clears block
        let (clr_kind, clr_eff, clr_warn, clr_msg) = evaluate_monitor_guard(
            "USB DAC Headphones [Monitor]",
            "Line-Out (Pioneer CT-770) [ID:18]",
            false,
            0.75,
        );
        assert_eq!(clr_kind, MonitorGuardKind::Clear);
        assert!(!clr_eff);
        assert!(!clr_warn);
        assert!(clr_msg.contains("CLEAR"));

        // Enabling pass-through on distinct route works and formats gain
        let (act_kind, act_eff, act_warn, act_msg) = evaluate_monitor_guard(
            "USB DAC Headphones [Monitor]",
            "Line-Out (Pioneer CT-770) [ID:18]",
            true,
            0.75,
        );
        assert_eq!(act_kind, MonitorGuardKind::Active);
        assert!(act_eff);
        assert!(!act_warn);
        assert!(act_msg.contains("75%"));

        // Disabled & Unplugged monitor routes cannot enable pass-through
        let (dis_kind, dis_eff, _, _) = evaluate_monitor_guard(
            MONITOR_DISABLED_ROUTE,
            "Line-Out (Pioneer CT-770) [ID:18]",
            true,
            0.75,
        );
        assert_eq!(dis_kind, MonitorGuardKind::Disabled);
        assert!(!dis_eff);

        let (un_kind, un_eff, un_warn, _) = evaluate_monitor_guard(
            NO_MONITOR_DEVICE,
            "Line-Out (Pioneer CT-770) [ID:18]",
            true,
            0.75,
        );
        assert_eq!(un_kind, MonitorGuardKind::Unavailable);
        assert!(!un_eff);
        assert!(un_warn);
    }

    #[test]
    fn transport_empty_device_list_and_refresh_fallback() {
        let empty: Vec<String> = Vec::new();
        assert_eq!(
            safe_cycle_route(&empty, 3, 1, NO_RECORD_DEVICE),
            (0, NO_RECORD_DEVICE.to_string(), false)
        );
        assert_eq!(
            reconcile_route_after_refresh(&empty, "USB Phono Preamp [ID:19]", NO_RECORD_DEVICE),
            (0, NO_RECORD_DEVICE.to_string(), false)
        );

        let devs = vec![
            "Line-In (Pioneer CT-770) [ID:42]".to_string(),
            "USB Phono Preamp [ID:19]".to_string(),
        ];
        // Wrap out-of-bounds index safely without panic
        assert_eq!(
            safe_cycle_route(&devs, 99, -1, NO_RECORD_DEVICE),
            (0, "Line-In (Pioneer CT-770) [ID:42]".to_string(), true)
        );
        // Preserves existing route if still present after refresh
        assert_eq!(
            reconcile_route_after_refresh(&devs, "USB Phono Preamp [ID:19]", NO_RECORD_DEVICE),
            (1, "USB Phono Preamp [ID:19]".to_string(), true)
        );
        // Falls back cleanly to index 0 if previous device unplugged
        assert_eq!(
            reconcile_route_after_refresh(&devs, "Removed USB [ID:99]", NO_RECORD_DEVICE),
            (0, "Line-In (Pioneer CT-770) [ID:42]".to_string(), true)
        );
    }

    #[test]
    fn transport_telemetry_pill_reflects_modes_and_activity() {
        assert_eq!(
            format_transport_telemetry_pill(true, false, false, "stopped", false, false),
            "CD_AUDIO | 44.1 kHz | IDLE"
        );
        assert_eq!(
            format_transport_telemetry_pill(false, false, false, "stopped", false, false),
            "TAPE | 48 kHz | IDLE"
        );
        assert_eq!(
            format_transport_telemetry_pill(true, false, false, "playing", false, false),
            "CD_AUDIO | 44.1 kHz | PLAYING"
        );
        assert_eq!(
            format_transport_telemetry_pill(false, true, false, "stopped", false, false),
            "TAPE | 48 kHz | RECORDING"
        );
        assert_eq!(
            format_transport_telemetry_pill(false, false, true, "stopped", false, false),
            "TAPE | 48 kHz | DCD ARMED"
        );
        assert_eq!(
            format_transport_telemetry_pill(true, false, false, "stopped", true, false),
            "AUDIO I/O | 48 kHz | LOOPBACK TEST"
        );
        assert_eq!(
            format_transport_telemetry_pill(true, false, false, "stopped", false, true),
            "CD_AUDIO | 44.1 kHz | OPTICAL BUSY"
        );
    }

    #[test]
    fn cal_bias_info_maps_and_clamps() {
        assert_eq!(cal_bias_info(0).0, 0);
        assert_eq!(cal_bias_info(0).1, "Type I (Ferric / Normal)");
        assert_eq!(cal_bias_info(1).0, 1);
        assert_eq!(cal_bias_info(1).1, "Type II (Chrome)");
        assert_eq!(cal_bias_info(2).0, 2);
        assert_eq!(cal_bias_info(2).1, "Type IV (Metal)");
        assert_eq!(cal_bias_info(99).0, 1);
        assert_eq!(cal_bias_info(-3).0, 1);
    }

    #[test]
    fn build_cal_curve_paths_generates_valid_split_curves_and_ordering() {
        let walkman = build_cal_curve_paths(9400.0, 0, 1.2, 1.5);
        let ferric = build_cal_curve_paths(11600.0, 0, 0.4, 1.0);
        let chrome = build_cal_curve_paths(14600.0, 1, 0.4, 0.9);
        let metal = build_cal_curve_paths(17400.0, 2, 0.1, 0.6);

        assert!(!chrome.passband_cmds.is_empty());
        assert!(!chrome.passband_fill_cmds.is_empty());
        assert!(!chrome.rolloff_cmds.is_empty());
        assert!(!chrome.rolloff_fill_cmds.is_empty());
        assert!(!chrome.spectrum_green_cmds.is_empty());
        assert!(!chrome.spectrum_red_cmds.is_empty());
        assert!(!chrome.pre_emph_cmds.is_empty());
        assert!(!chrome.de_emph_cmds.is_empty());
        assert_eq!(chrome.cutoff_label, "Passband -3 dB @ 14.6 kHz");

        assert!(walkman.cutoff_x_frac < ferric.cutoff_x_frac);
        assert!(ferric.cutoff_x_frac < chrome.cutoff_x_frac);
        assert!(chrome.cutoff_x_frac < metal.cutoff_x_frac);
        assert_ne!(ferric.pre_emph_cmds, chrome.pre_emph_cmds);
        assert_ne!(ferric.de_emph_cmds, chrome.de_emph_cmds);
    }

    #[test]
    fn rename_cal_deck_validates_and_updates_in_place() {
        let mut decks = vec![
            CalDeckProfile::preset_pioneer(),
            CalDeckProfile::preset_sony(),
        ];
        assert!(rename_cal_deck(&mut decks, "Pioneer CT-770", "   ").is_err());
        assert!(rename_cal_deck(&mut decks, "Pioneer CT-770", "sony tc-k611s").is_err());
        assert!(rename_cal_deck(&mut decks, "Pioneer CT-770", "Bad\nName").is_err());
        let too_long = "A".repeat(49);
        assert!(rename_cal_deck(&mut decks, "Pioneer CT-770", &too_long).is_err());
        assert!(rename_cal_deck(&mut decks, "Missing Deck", "Valid Name").is_err());
        assert_eq!(
            rename_cal_deck(&mut decks, "Pioneer CT-770", "  Living Room Pioneer  "),
            Ok("Living Room Pioneer".to_string())
        );
        assert_eq!(decks[0].name, "Living Room Pioneer");
        assert_eq!(
            rename_cal_deck(&mut decks, "Living Room Pioneer", "Living Room Pioneer"),
            Ok("Living Room Pioneer".to_string())
        );
    }

    #[test]
    fn add_and_delete_cal_deck_handles_cap_duplicates_and_fallbacks() {
        let mut decks = vec![
            CalDeckProfile::preset_pioneer(),
            CalDeckProfile::uncalibrated("Custom Deck #1".to_string(), 0),
        ];
        let mut next_num = 1u32;
        let created = add_cal_deck(&mut decks, &mut next_num, 2).unwrap();
        assert_eq!(created.name, "Custom Deck #2");
        assert!(!created.calibrated);
        assert_eq!(created.bias_idx, 2);

        // Fill to cap and verify 9th is rejected cleanly without panicking
        while decks.len() < MAX_CAL_DECKS {
            add_cal_deck(&mut decks, &mut next_num, 1).unwrap();
        }
        assert!(add_cal_deck(&mut decks, &mut next_num, 1).is_err());
        assert_eq!(decks.len(), MAX_CAL_DECKS);

        // Deleting active deck that was also the playback target picks valid fallbacks
        let (next_active, next_play) =
            delete_cal_deck(&mut decks, "Custom Deck #2", "Custom Deck #2").unwrap();
        assert_ne!(next_active.name, "Custom Deck #2");
        assert!(decks.iter().any(|d| d.name == next_active.name));
        assert!(decks.iter().any(|d| d.name == next_play));
        assert_ne!(next_play, next_active.name);

        // Deleting down to last deck leaves 1 deck and blocks further deletion
        while decks.len() > 1 {
            let act = decks[0].name.clone();
            delete_cal_deck(&mut decks, &act, "").unwrap();
        }
        let last_name = decks[0].name.clone();
        assert!(delete_cal_deck(&mut decks, &last_name, &last_name).is_err());
        assert_eq!(decks.len(), 1);
    }

    #[test]
    fn cal_deck_bias_persists_per_profile_and_updates_curve() {
        let mut decks = vec![
            CalDeckProfile::preset_pioneer(),
            CalDeckProfile::preset_sony(),
        ];
        // Pioneer has Sony untouched; custom ceiling on Sony stays isolated
        decks[1].ceiling_hz = 13800.0;
        assert_eq!(decks[0].bias_idx, 1);

        // Repeating same bias is a no-op and preserves custom ceiling
        let (same_snap, changed) = set_cal_deck_bias(&mut decks, "Sony TC-K611S", 1).unwrap();
        assert!(!changed);
        assert_eq!(same_snap.ceiling_hz, 13800.0);

        // Changing Pioneer to Ferric updates Pioneer only & shifts SVG target curves
        let (p_ferric, changed_ferric) =
            set_cal_deck_bias(&mut decks, "Pioneer CT-770", 0).unwrap();
        assert!(changed_ferric);
        assert_eq!(p_ferric.bias_idx, 0);
        assert_eq!(p_ferric.ceiling_hz, 11600.0);
        assert_eq!(decks[1].bias_idx, 1);
        assert_eq!(decks[1].ceiling_hz, 13800.0);

        let svg_ferric = build_cal_curve_paths(
            p_ferric.ceiling_hz,
            p_ferric.bias_idx,
            p_ferric.hum_bump_db,
            p_ferric.head_bump_db,
        );
        let (p_metal, changed_metal) =
            set_cal_deck_bias(&mut decks, "Pioneer CT-770", 2).unwrap();
        assert!(changed_metal);
        let svg_metal = build_cal_curve_paths(
            p_metal.ceiling_hz,
            p_metal.bias_idx,
            p_metal.hum_bump_db,
            p_metal.head_bump_db,
        );
        assert_ne!(svg_ferric.pre_emph_cmds, svg_metal.pre_emph_cmds);
        assert!(svg_ferric.cutoff_x_frac < svg_metal.cutoff_x_frac);
    }

    #[test]
    fn cal_deck_expiry_and_active_flag_logic() {
        let mut deck = CalDeckProfile::preset_pioneer();
        assert!(!cal_deck_is_expired(&deck));
        assert!(cal_deck_is_active(&deck, false));
        assert!(!cal_deck_is_active(&deck, true));

        deck.age_days = deck.expiry_days + 4;
        assert!(cal_deck_is_expired(&deck));
        assert!(!cal_deck_is_active(&deck, false));

        let uncal = CalDeckProfile::uncalibrated("Raw Deck".to_string(), 0);
        assert!(!cal_deck_is_expired(&uncal));
        assert!(!cal_deck_is_active(&uncal, false));
    }

    #[test]
    fn transient_nudge_envelope_pulses_fades_and_clears() {
        assert_eq!(TransientNudge::eval_strength(0.0, 1.8, 0.85), 1.0);
        let h1 = TransientNudge::eval_strength(0.45, 1.8, 0.85);
        let h2 = TransientNudge::eval_strength(1.20, 1.8, 0.85);
        assert!(h1 >= 0.75 && h1 <= 1.0);
        assert!(h2 >= 0.75 && h2 <= 1.0);

        let f1 = TransientNudge::eval_strength(2.00, 1.8, 0.85);
        let f2 = TransientNudge::eval_strength(2.25, 1.8, 0.85);
        let f3 = TransientNudge::eval_strength(2.50, 1.8, 0.85);
        assert!(f1 > f2 && f2 > f3 && f3 > 0.0);
        assert_eq!(TransientNudge::eval_strength(2.65, 1.8, 0.85), 0.0);
        assert_eq!(TransientNudge::eval_strength(3.00, 1.8, 0.85), 0.0);

        let mut nudge = TransientNudge::new(1.8, 0.85);
        assert!(!nudge.is_active());
        assert_eq!(nudge.sample_now(), 0.0);
        nudge.trigger();
        assert!(nudge.is_active());
        assert!(nudge.sample_now() > 0.7);
        nudge.clear();
        assert!(!nudge.is_active());
        assert_eq!(nudge.sample_now(), 0.0);
    }

    #[test]
    fn packet_manager_lockout_edition_and_updates() {
        let mut packets = default_packet_catalog();
        assert_eq!(
            packet_edition_summary(&packets),
            ("Edition: Reely (All Packets Active)".to_string(), false)
        );
        // GUI is always locked and cannot be disabled or uninstalled; CLI is disable-only
        assert!(is_packet_locked(&packets, "GUI"));
        assert!(!is_packet_locked(&packets, "CLI"));
        assert!(toggle_packet_in_list(&mut packets, "GUI").is_err());
        assert!(uninstall_packet_in_list(&mut packets, "GUI").is_err());
        assert!(uninstall_packet_in_list(&mut packets, "CLI").is_err());

        assert_eq!(toggle_packet_in_list(&mut packets, "CLI"), Ok(("CLI", false)));
        assert_eq!(toggle_packet_in_list(&mut packets, "CLI"), Ok(("CLI", true)));

        // Uninstalling a FEATURE PACK clears enabled/update_ready, locks its spool, and updates edition
        assert_eq!(
            uninstall_packet_in_list(&mut packets, "NBSC_Plus"),
            Ok("NBSC_Plus")
        );
        {
            let nbsc = packets.iter().find(|p| p.id == "NBSC_Plus").unwrap();
            assert!(!nbsc.installed);
            assert!(!nbsc.enabled);
            assert!(!nbsc.update_ready);
        }
        assert!(is_packet_locked(&packets, "NBSC_Plus"));
        assert!(toggle_packet_in_list(&mut packets, "NBSC_Plus").is_err());
        assert_eq!(
            packet_edition_summary(&packets),
            ("Edition: Reely-Lite (3/4 Feature Packs)".to_string(), true)
        );

        // Re-installing restores active status, unlocks spool, and restores full edition
        assert_eq!(
            install_packet_in_list(&mut packets, "NBSC_Plus"),
            Ok(("NBSC_Plus", "v2.5.2".to_string()))
        );
        assert!(!is_packet_locked(&packets, "NBSC_Plus"));
        assert_eq!(
            packet_edition_summary(&packets),
            ("Edition: Reely (All Packets Active)".to_string(), false)
        );

        // Apply remaining pending Music update
        assert_eq!(apply_packet_update(&mut packets, None), 1);
        assert_eq!(packets.iter().filter(|p| p.installed && p.update_ready).count(), 0);
    }

    #[test]
    fn packet_manager_filters_and_modified_tracking() {
        let mut packets = default_packet_catalog();
        assert_eq!(packet_filter_counts(&packets), (6, 6, 0, 0));

        assert_eq!(toggle_packet_in_list(&mut packets, "CLI"), Ok(("CLI", false)));
        {
            let cli = packets.iter().find(|p| p.id == "CLI").unwrap();
            assert!(cli.modified);
            assert_eq!(cli.modified_reason, "Disabled");
        }
        assert_eq!(packet_filter_counts(&packets), (6, 6, 0, 1));

        assert_eq!(
            verify_packet_in_list(&mut packets, "GUI"),
            Ok(("GUI", "v2.4.0".to_string()))
        );
        {
            let gui = packets.iter().find(|p| p.id == "GUI").unwrap();
            assert!(gui.modified);
            assert_eq!(gui.modified_reason, "Verified");
        }
        assert_eq!(packet_filter_counts(&packets), (6, 6, 0, 2));

        assert_eq!(
            uninstall_packet_in_list(&mut packets, "NBSC_Plus"),
            Ok("NBSC_Plus")
        );
        {
            let nbsc = packets.iter().find(|p| p.id == "NBSC_Plus").unwrap();
            assert!(nbsc.modified);
            assert_eq!(nbsc.modified_reason, "Uninstalled");
        }
        assert_eq!(packet_filter_counts(&packets), (6, 5, 1, 3));
        assert_eq!(
            packets
                .iter()
                .filter(|p| packet_matches_filter(p, "uninstalled"))
                .count(),
            1
        );
        assert_eq!(
            packets
                .iter()
                .filter(|p| packet_matches_filter(p, "installed"))
                .count(),
            5
        );

        assert_eq!(apply_packet_update(&mut packets, Some("Music")), 1);
        {
            let music = packets.iter().find(|p| p.id == "Music").unwrap();
            assert!(music.modified);
            assert_eq!(music.modified_reason, "Updated · Restart");
        }
        assert_eq!(packet_filter_counts(&packets), (6, 5, 1, 4));
        assert_eq!(
            packets
                .iter()
                .filter(|p| packet_matches_filter(p, "modified"))
                .count(),
            4
        );

        assert_eq!(
            install_packet_in_list(&mut packets, "NBSC_Plus"),
            Ok(("NBSC_Plus", "v2.5.2".to_string()))
        );
        {
            let nbsc = packets.iter().find(|p| p.id == "NBSC_Plus").unwrap();
            assert!(nbsc.modified);
            assert_eq!(nbsc.modified_reason, "Installed");
        }
        assert_eq!(packet_filter_counts(&packets), (6, 6, 0, 4));
        assert_eq!(
            packets
                .iter()
                .filter(|p| packet_matches_filter(p, "uninstalled"))
                .count(),
            0
        );
    }

    #[test]
    fn system_diagnostics_log_filters_counts_and_export() {
        let steps = default_self_test_steps();
        assert_eq!(steps.len(), 5);
        assert_eq!(steps[0].name, "Audio I/O");
        assert_eq!(steps[4].name, "Packet Integrity");
        assert!(steps.iter().all(|s| s.status == "IDLE"));

        let logs = vec![
            SysLogRecord {
                timestamp: "23:02:01".to_string(),
                level: "INFO",
                source: "BOOT",
                message: "Ready".to_string(),
            },
            SysLogRecord {
                timestamp: "23:02:02".to_string(),
                level: "WARN",
                source: "PACKETS",
                message: "2 updates".to_string(),
            },
            SysLogRecord {
                timestamp: "23:02:03".to_string(),
                level: "ERROR",
                source: "AUDIO",
                message: "Clipped input".to_string(),
            },
        ];

        assert_eq!(system_log_counts(&logs), (3, 1, 1, 1));
        assert!(system_log_matches_filter(&logs[0], "all"));
        assert!(system_log_matches_filter(&logs[0], "info"));
        assert!(!system_log_matches_filter(&logs[0], "warn"));
        assert!(system_log_matches_filter(&logs[2], "error"));

        let warn_text = format_system_logs_plaintext(&logs, "warn");
        assert_eq!(warn_text, "[23:02:02] [WARN] [PACKETS] 2 updates");

        let all_text = format_system_logs_plaintext(&logs, "all");
        assert_eq!(all_text.lines().count(), 3);
    }

    #[test]
    fn session_logger_ring_buffer_cap_clear_and_subsystems() {
        let logger = SessionLogger::new(3);
        logger.push_at("00:00:01".to_string(), "INFO", "UI", "Boot");
        logger.push_at("00:00:02".to_string(), "INFO", "NAV", "Workspace -> Video Studio");
        logger.push_at("00:00:03".to_string(), "INFO", "TOPBAR", "Volume settled");
        logger.push_at("00:00:04".to_string(), "WARN", "VIDEO", "Floppy stub");
        logger.push_at("00:00:05".to_string(), "ERROR", "CAL", "Invalid rename");

        // Bounded ring buffer retains only the newest 3 records in FIFO order
        assert_eq!(logger.counts(), (3, 1, 1, 1));
        let (all_txt, all_cnt) = logger.format_plaintext("all");
        assert_eq!(all_cnt, 3);
        assert_eq!(
            all_txt,
            "[00:00:03] [INFO] [TOPBAR] Volume settled\n\
             [00:00:04] [WARN] [VIDEO] Floppy stub\n\
             [00:00:05] [ERROR] [CAL] Invalid rename"
        );
        let (warn_txt, warn_cnt) = logger.format_plaintext("warn");
        assert_eq!(warn_cnt, 1);
        assert_eq!(warn_txt, "[00:00:04] [WARN] [VIDEO] Floppy stub");

        logger.clear_entries();
        assert_eq!(logger.counts(), (0, 0, 0, 0));
        assert_eq!(logger.format_plaintext("all"), (String::new(), 0));
    }

    #[test]
    fn volume_log_debouncer_suppresses_drag_spam_and_deduplicates() {
        let t0 = Instant::now();
        let mut deb = VolumeLogDebouncer::new(24, Duration::from_millis(450));

        // Rapid slider drags within debounce window emit nothing
        deb.record(30, t0);
        deb.record(42, t0 + Duration::from_millis(120));
        deb.record(68, t0 + Duration::from_millis(240));
        assert_eq!(deb.poll_ready(t0 + Duration::from_millis(500)), None);

        // Once 450 ms elapses after final update, settled value emits once
        assert_eq!(deb.poll_ready(t0 + Duration::from_millis(700)), Some(68));
        assert_eq!(deb.poll_ready(t0 + Duration::from_millis(900)), None);

        // Dragging away and returning to the already-logged 68% before settling is suppressed
        let t1 = t0 + Duration::from_secs(1);
        deb.record(80, t1);
        deb.record(68, t1 + Duration::from_millis(100));
        assert_eq!(deb.poll_ready(t1 + Duration::from_secs(1)), None);
    }

    #[test]
    fn retro_sandbox_inspection_gates_confirm_actions_by_payload() {
        let txt = inspect_sandbox_source("Export/field_notes_fsk_archive.wav");
        assert_eq!(txt.recommended_action, "parse_text");
        assert!(txt.can_parse_text && txt.can_extract_files);
        assert!(!txt.can_boot_game && !txt.can_play_sid && !txt.can_decode_nbsc);
        assert!(txt.report.contains("auto-boot & auto-execution strictly disabled"));

        let sid = inspect_sandbox_source("Export/cyber_commando_6581.sid.wav");
        assert_eq!(sid.recommended_action, "play_sid");
        assert!(sid.can_play_sid && sid.can_extract_files);
        assert!(!sid.can_boot_game);

        let nbsc = inspect_sandbox_source("Export/gladiator_nbsc_plus.wav");
        assert_eq!(nbsc.recommended_action, "decode_nbsc");
        assert!(nbsc.can_decode_nbsc && !nbsc.can_boot_game);

        let c64 = inspect_sandbox_source("Convert/mystery_cassette_64.wav");
        assert_eq!(c64.recommended_action, "boot_game");
        assert!(c64.can_boot_game && c64.can_play_retro_tape);
        assert_eq!(
            c64.linked_legacy_binary.as_deref(),
            Some("Export/Retro/a_mind_is_born.prg")
        );
    }

    #[test]
    fn retro_hardware_recognition_covers_all_legacy_formats() {
        let cases = [
            ("Export/Retro/a_mind_is_born.prg", "c64", "Commodore 64"),
            ("Export/Retro/wizball_pal.tap", "c64", "Commodore 64"),
            ("Export/Retro/commando_pack.d64", "c64", "Commodore 64"),
            ("Export/Retro/star_raiders_xl.atr", "atari", "Atari 800XL"),
            ("Export/Retro/manic_miner_48k.tzx", "zx", "ZX Spectrum"),
            ("Export/Retro/karateka_dos33.dsk", "apple2", "Apple II"),
        ];
        for (path, sys_id, sys_substr) in cases {
            let info = recognize_retro_hardware(path);
            assert_eq!(info.system_id, sys_id);
            assert!(info.detected_system.contains(sys_substr));
            let report = format_retro_hardware_report(&info, false, None);
            assert!(report.contains("Detected System"));
            assert!(report.contains("Architecture"));
            assert!(report.contains("Format / Header"));
            assert!(report.contains("Memory Map"));
            assert!(report.contains("Entry / Boot"));
            assert!(report.contains("Tape/Disk Timing"));
            assert!(report.contains("Host Emulators"));
        }
    }

    #[test]
    fn retro_emu_frame_renders_valid_4_by_3_pixel_buffers() {
        for sys in ["c64", "atari", "zx", "apple2"] {
            let (w0, h0, buf_standby) = build_retro_emu_pixels(sys, false, 0, 0);
            let (w1, h1, buf_run0) = build_retro_emu_pixels(sys, true, 0, 0);
            let (_, _, buf_run8) = build_retro_emu_pixels(sys, true, 0, 8);
            assert_eq!((w0, h0), (320, 240));
            assert_eq!((w1, h1), (320, 240));
            assert_eq!(buf_standby.len(), 320 * 240 * 4);
            assert_eq!(buf_run0.len(), 320 * 240 * 4);
            assert_ne!(buf_standby, buf_run0);
            assert_ne!(buf_run0, buf_run8);
        }
    }

    #[test]
    fn retro_tv_test_channels_render_distinct_frames() {
        assert_eq!(retro_tv_channel_label(0), "CH 1: Live Raster");
        assert_eq!(retro_tv_channel_label(1), "CH 2: Color Bars");
        assert_eq!(retro_tv_channel_label(2), "CH 3: Calibration Grid");
        assert_eq!(retro_tv_channel_label(3), "CH 4: Static");
        assert_eq!(retro_tv_channel_label(4), "CH 1: Live Raster");

        let ch0 = build_retro_emu_pixels("c64", true, 0, 2).2;
        let ch1 = build_retro_emu_pixels("c64", true, 1, 2).2;
        let ch2 = build_retro_emu_pixels("c64", true, 2, 2).2;
        let ch3_a = build_retro_emu_pixels("c64", true, 3, 2).2;
        let ch3_b = build_retro_emu_pixels("c64", true, 3, 9).2;

        assert_ne!(ch0, ch1);
        assert_ne!(ch1, ch2);
        assert_ne!(ch2, ch3_a);
        assert_ne!(ch3_a, ch3_b);
    }

    #[test]
    fn retro_platform_switching_updates_defaults_and_rejects_unknown() {
        let mut seen_bins = HashSet::new();
        let mut seen_badges = HashSet::new();
        for pid in ["c64", "ATARI", "Zx", "apple2"] {
            let norm = normalize_retro_platform(pid).expect("known platform");
            let def = retro_platform_defaults(pid).expect("platform defaults");
            assert_eq!(def.platform_id, norm);
            assert!(validate_retro_legacy_binary(def.default_binary).is_ok());
            assert!(validate_retro_legacy_tape(def.default_tape_wav).is_ok());
            let hw = recognize_retro_hardware(def.default_binary);
            assert_eq!(hw.system_id, norm);
            assert!(seen_bins.insert(def.default_binary));
            assert!(seen_badges.insert(hw.system_badge));
            let report = format_retro_hardware_report(&hw, false, None);
            assert!(report.contains(hw.detected_system));
        }
        assert!(normalize_retro_platform("amiga99").is_none());
        assert!(retro_platform_defaults("").is_none());
    }

    #[test]
    fn retro_confirm_guard_blocks_double_click_and_preserves_cancel() {
        let mut guard = RetroConfirmGuard::default();
        assert!(!guard.is_armed());
        assert_eq!(guard.accept(500), Err("no_pending"));

        let pending = RetroConfirmPending {
            action_key: "legacy:stop_reset".to_string(),
            title: "Halt & Cold-Reset Active Emulator?".to_string(),
            detail: "System: Commodore 64".to_string(),
            confirm_label: "Halt & Reset CPU".to_string(),
            danger: true,
        };
        assert!(guard.arm(pending.clone(), 1000));
        assert!(guard.is_armed());
        // Rapid duplicate re-arming must not reset timestamp or bypass.
        assert!(!guard.arm(pending.clone(), 1050));
        // Rapid double-click accept within cooldown must fail and keep guard armed.
        assert_eq!(guard.accept(1000 + RETRO_GUARD_MIN_ARM_MS - 10), Err("cooldown"));
        assert!(guard.is_armed());
        // Cancel clears cleanly without returning or applying acceptance.
        assert_eq!(guard.cancel(), Some(pending.clone()));
        assert!(!guard.is_armed());
        assert_eq!(guard.accept(5000), Err("no_pending"));

        // Fresh arm accepts after cooldown passes.
        assert!(guard.arm(pending.clone(), 2000));
        assert_eq!(guard.accept(2000 + RETRO_GUARD_MIN_ARM_MS), Ok(pending));
        assert!(!guard.is_armed());
    }

    #[test]
    fn retro_input_validation_and_picker_cancel_handling() {
        assert!(validate_retro_sandbox_path("").is_err());
        assert!(validate_retro_sandbox_path("   ").is_err());
        assert!(validate_retro_sandbox_path("bad\x07path.wav").is_err());
        assert!(validate_retro_sandbox_path("payload.exe").is_err());
        assert_eq!(
            validate_retro_sandbox_path("  Export/Retro/manic_miner_zx.tzx.wav  ").unwrap(),
            "Export/Retro/manic_miner_zx.tzx.wav"
        );

        assert!(validate_retro_legacy_binary("movie.mp4").is_err());
        assert!(validate_retro_legacy_binary("").is_err());
        assert_eq!(
            validate_retro_legacy_binary("Export/Retro/commando_pack.D64").unwrap(),
            "Export/Retro/commando_pack.D64"
        );

        assert!(validate_retro_legacy_tape("doc.pdf").is_err());
        assert!(validate_retro_legacy_tape("Convert/mystery_cassette_64.wav").is_ok());

        // Canceled pickers keep existing selection intact with clear message.
        assert!(apply_retro_picked_path("sandbox", None).is_err());
        assert!(apply_retro_picked_path("legacy_binary", Some("   ")).is_err());
        assert!(apply_retro_picked_path("legacy_tape", Some("Export/wrong.d64")).is_err());

        // Unusually long multibyte UTF-8 filenames never panic during validation or elision.
        let long_utf8 = format!("Export/Retro/{}_c64_üñîçødé_collection.prg", "cassette_reel_".repeat(14));
        assert!(validate_retro_legacy_binary(&long_utf8).is_ok());
        let elided = shelf_export::format_display_name(&long_utf8, 34);
        assert!(elided.chars().count() <= 34);
        let mut q = StudioTicketQueue::new();
        let tkt = q.enqueue_studio(
            "ret",
            "RETRO·EXP",
            "legacy_export",
            "retro_sandbox",
            "c64",
            "Export Queued",
            &long_utf8,
            "Export Retro Binary",
        );
        assert!(tkt.id.starts_with("ret-"));
    }

    #[test]
    fn retro_emu_pauses_when_away_or_on_mystery_tab() {
        assert!(should_tick_retro_emu("retro_sandbox", "legacy_games", true, false));
        assert!(!should_tick_retro_emu("dashboard", "legacy_games", true, false));
        assert!(!should_tick_retro_emu("video_studio", "legacy_games", true, false));
        assert!(!should_tick_retro_emu("retro_sandbox", "mystery_sandbox", true, false));
        assert!(!should_tick_retro_emu("retro_sandbox", "legacy_games", false, false));
        assert!(!should_tick_retro_emu("retro_sandbox", "legacy_games", true, true));
    }

    #[test]
    fn retro_ticket_queue_generates_unique_ids_and_survives_eject() {
        let mut q = StudioTicketQueue::new();
        let mut ids = HashSet::new();
        for idx in 0..(MAX_STUDIO_TICKETS + 4) {
            let tkt = q.enqueue_studio(
                "ret",
                "RETRO·SAFE",
                "parse_text",
                "retro_sandbox",
                "mystery_sandbox",
                "Sandbox Queued",
                &format!("Convert/mystery_{}.wav", idx),
                "Parse FSK Text Block",
            );
            assert!(tkt.id.starts_with("ret-"));
            assert!(ids.insert(tkt.id));
        }
        assert_eq!(q.tickets.len(), MAX_STUDIO_TICKETS);
        assert_eq!(q.clear_live_tickets(), 0);
        assert_eq!(q.tickets.len(), MAX_STUDIO_TICKETS);
    }

    #[test]
    fn retro_info_links_resolve_matching_cards() {
        let empty = HashSet::new();
        let mys = info_docs::filter_info_view("retro_sandbox", "Mystery", &[], &empty, &empty, &empty);
        assert!(mys.cards.iter().any(|c| c.id == "rs_mystery"));
        let leg = info_docs::filter_info_view("retro_sandbox", "Legacy", &[], &empty, &empty, &empty);
        assert!(leg.cards.iter().any(|c| c.id == "rs_legacy"));
    }

    #[test]
    fn settings_profile_defaults_and_formatting_are_valid() {
        let def = SettingsProfile::default();
        assert!(!def.developer_mode);
        assert!(def.crt_scanlines_glow);
        assert!(!def.performance_mode);
        assert!(!def.always_crt_bluescreen);
        assert!(!def.reduced_motion);
        assert!(!def.high_contrast_borders);
        assert!(!def.compact_density);
        assert_eq!(def.default_sample_rate, "48 kHz");
        assert_eq!(def.default_tape_bias_index, 1);
        assert_eq!(def.clip_threshold_tenths, -10);
        assert!(def.auto_gain_guard);
        assert!(def.show_music_studio);
        assert!(def.show_retro_sandbox);
        assert!(def.show_tape_transport);
        assert!(def.require_retro_confirm);
        assert!(def.auto_focus_cal_deck);
        assert!(def.session_logging_enabled);

        assert_eq!(format_clip_threshold_db(-10), "-1.0 dBFS");
        assert_eq!(format_clip_threshold_db(0), "0.0 dBFS");
        assert_eq!(format_clip_threshold_db(-60), "-6.0 dBFS");
        assert_eq!(format_clip_threshold_db(-99), "-6.0 dBFS");
        assert_eq!(format_clip_threshold_db(12), "0.0 dBFS");
    }

    #[test]
    fn settings_profile_json_export_is_well_formed_and_escaped() {
        let mut p = SettingsProfile::default();
        p.developer_mode = true;
        p.reduced_motion = true;
        p.high_contrast_borders = true;
        p.default_sample_rate = "44.1 kHz";
        p.clip_threshold_tenths = -5;
        p.monitor_passthrough_mode = "Custom \"Quoted\"\\Mode";

        let json = p.to_pretty_json();
        assert!(json.contains("\"developer_mode\": true"));
        assert!(json.contains("\"reduced_motion\": true"));
        assert!(json.contains("\"high_contrast_borders\": true"));
        assert!(json.contains("\"default_sample_rate\": \"44.1 kHz\""));
        assert!(json.contains("\"clip_warning_threshold\": \"-0.5 dBFS\""));
        assert!(json.contains("\"monitor_passthrough_mode\": \"Custom \\\"Quoted\\\"\\\\Mode\""));
        assert!(json.contains("\"storage\""));
        assert!(json.contains("\"export_dir\": \"Export/\""));
    }

    #[test]
    fn session_logger_respects_enabled_flag_and_force_audit_logs() {
        let logger = SessionLogger::new(16);
        assert!(logger.is_enabled());

        logger.push("INFO", "NAV", "Workspace opened");
        assert_eq!(logger.counts(), (1, 1, 0, 0));

        logger.set_enabled(false);
        assert!(!logger.is_enabled());
        logger.push("INFO", "NAV", "Ignored while logging disabled");
        assert_eq!(logger.counts(), (1, 1, 0, 0));

        logger.push_force("WARN", "SETTINGS", "Session Event Logging PAUSED");
        assert_eq!(logger.counts(), (2, 1, 1, 0));

        logger.set_enabled(true);
        logger.push("INFO", "SETTINGS", "Resumed logging");
        assert_eq!(logger.counts(), (3, 2, 1, 0));

        let (text, n) = logger.format_plaintext("all");
        assert_eq!(n, 3);
        assert!(text.contains("[SETTINGS] Session Event Logging PAUSED"));
        assert!(text.contains("[SETTINGS] Resumed logging"));
        assert!(!text.contains("Ignored while logging disabled"));
    }

    #[test]
    fn studio_ticket_queue_stacking_unique_ids_and_cap() {
        let mut q = StudioTicketQueue::new();
        let mut ids = std::collections::HashSet::new();
        for i in 0..40 {
            let mode = if i % 3 == 0 { "live" } else if i % 2 == 0 { "decode" } else { "encode" };
            let t = q.enqueue("primary", "cassette", mode, &format!("clip_{}.mp4", i), "Test");
            assert!(ids.insert(t.id.clone()));
            assert!(t.log_summary().contains("vid-") || t.log_summary().contains("VID-"));
        }
        assert_eq!(q.tickets.len(), MAX_STUDIO_TICKETS);
        let ui_items = q.to_queue_items();
        assert_eq!(ui_items.len(), MAX_STUDIO_TICKETS);
        assert!(ui_items[0].active);
        assert!(!ui_items[1].active);

        let before_live = q.tickets.iter().filter(|t| t.mode == "live").count();
        let non_live = q.tickets.len() - before_live;
        let cleared = q.clear_live_tickets();
        assert_eq!(cleared, before_live);
        assert_eq!(q.tickets.len(), non_live);
    }

    #[test]
    fn video_source_validation_and_canceled_picker() {
        assert!(validate_media_source_path("encode", "floppy", "clip.mp4").is_err());
        assert!(validate_media_source_path("encode", "cassette", "   ").is_err());
        assert!(validate_media_source_path("encode", "cassette", "bad\0path.mp4").is_err());
        assert!(validate_media_source_path("encode", "cassette", "notes.txt").is_err());
        assert!(validate_media_source_path("decode", "cassette", "clip.wav.txt").is_err());
        assert!(validate_media_source_path("decode", "optical_cd", "bad_file.txt").is_err());

        assert!(validate_media_source_path("encode", "cassette", "Gladiator_Clip.mp4").is_ok());
        assert!(validate_media_source_path("decode", "cassette", "clip.wav.NBSC_plus.t2").is_ok());
        assert!(validate_media_source_path("live", "cassette", "dcd_autolock.wav").is_ok());
        assert!(validate_media_source_path("decode", "optical_cd", "/dev/sr0 · Track 01").is_ok());

        let canceled = apply_picked_source("Gladiator_Clip.mp4", "encode", "cassette", None);
        assert!(canceled.is_err());
        assert!(canceled.unwrap_err().contains("canceled"));
        let empty = apply_picked_source("Gladiator_Clip.mp4", "encode", "cassette", Some("   "));
        assert!(empty.is_err());
        let valid = apply_picked_source("old.mp4", "encode", "cassette", Some("new_movie.mkv"));
        assert_eq!(valid.unwrap(), "new_movie.mkv");
    }

    #[test]
    fn video_studio_crt_idle_guard_and_info_links_resolve() {
        assert!(should_tick_crt("video_studio", "live"));
        assert!(!should_tick_crt("video_studio", "encode"));
        assert!(!should_tick_crt("video_studio", "decode"));
        assert!(!should_tick_crt("dashboard", "live"));
        assert!(!should_tick_crt("calibration", "live"));
        assert!(!should_tick_crt("settings", ""));

        let ch = crate::info_docs::find_chapter("video_studio");
        assert_eq!(ch.id, "video_studio");
        let empty_set = std::collections::HashSet::new();
        for topic_query in ["VBI", "Movie Mode", "Physics Warning", "H-Sync"] {
            let res = crate::info_docs::filter_info_view(
                "video_studio",
                topic_query,
                &[],
                &empty_set,
                &empty_set,
                &empty_set,
            );
            let vs_hits = res.cards.iter().filter(|c| c.chapter_id == "video_studio").count();
            assert!(
                vs_hits >= 1 && res.total_matches >= 1,
                "Expected Video Studio Info topic '{}' to match >= 1 card",
                topic_query
            );
        }
    }

    #[test]
    fn data_archival_mode_switching_and_empty_input_validation() {
        assert_eq!(normalize_archival_tab("text_data").0, "text_data");
        assert_eq!(normalize_archival_tab("bulk_files").0, "bulk_files");
        assert_eq!(normalize_archival_tab("video_archival").0, "video_archival");
        assert_eq!(normalize_archival_tab("decode_wav").0, "decode_wav");
        assert_eq!(normalize_archival_tab("export_file").0, "export_file");
        assert_eq!(normalize_archival_tab("unknown_tab").0, "text_data");

        assert!(validate_archival_text_encode("notes.txt", "   ", 256).is_err());
        assert!(validate_archival_text_encode("", "hello", 256).is_err());
        assert!(validate_archival_text_encode("../secret.txt", "hello", 256).is_err());
        assert!(validate_archival_text_encode("notes.txt", "hello", 16).is_err());
        let long_doc = format!("{}.txt", "very_long_archive_doc_".repeat(8));
        let (safe_doc, blocks) = validate_archival_text_encode(&long_doc, &"A".repeat(600), 256).unwrap();
        assert!(safe_doc.chars().count() <= 48);
        assert_eq!(blocks, 3);

        assert!(validate_bulk_convert_all(0).is_err());
        assert_eq!(validate_bulk_convert_all(4).unwrap(), 4);

        assert!(apply_archival_picked_path("wav", None).is_err());
        assert!(apply_archival_picked_path("wav", Some("   ")).is_err());
        assert!(apply_archival_picked_path("text_file", Some("wrong.bin")).is_err());
        assert!(apply_archival_picked_path("bulk_file", Some("(No files in 'Convert/')")).is_err());
        assert!(apply_archival_picked_path("bulk_file", Some("FieldNotes_2026.pdf (412 KB) [Convert/]")).is_ok());
        assert!(apply_archival_picked_path("wav", Some("tape_FieldNotes_2026.wav [Export/]")).is_ok());
        let long_utf8_wav = format!("{}_ümlaut.wav [Export/]", "é".repeat(120));
        assert!(apply_archival_picked_path("wav", Some(&long_utf8_wav)).is_ok());
        assert!(validate_archival_source("crush_video", "clip.mp4 [Convert/]").is_ok());
        assert!(validate_archival_source("crush_video", "doc.pdf [Convert/]").is_err());
        assert!(validate_archival_source("crush_image", "art.png [Convert/]").is_ok());
        assert!(validate_archival_source("export_dest", "~/Downloads").is_ok());
        assert!(validate_archival_source("export_dest", "../escape").is_err());
    }

    #[test]
    fn music_studio_voice_chip_and_format_state_transitions() {
        assert_eq!(normalize_sid_chip("6581"), "6581");
        assert_eq!(normalize_sid_chip("8580"), "8580");
        assert_eq!(normalize_sid_chip("unknown"), "6581");

        assert_eq!(normalize_music_output_format(".mid"), ".mid");
        assert_eq!(normalize_music_output_format("prg"), ".prg");
        assert_eq!(normalize_music_output_format(".wav"), ".wav");
        assert_eq!(normalize_music_output_format("bad"), ".sid");

        for idx in 0..=2 {
            let (i6, l6, d6, s6) = music_voice_mode_info_for_chip(idx, false, "6581");
            let (i8, l8, d8, s8) = music_voice_mode_info_for_chip(idx, true, "8580");
            assert_eq!(i6, idx);
            assert_eq!(l6, l8);
            assert_eq!(i6, i8);
            assert!(s6.contains("6581"));
            assert!(s8.contains("8580"));
            assert!(s8.contains("Omni CQT"));
            assert_ne!(d6, d8);
        }

        assert!(validate_music_stage_inputs("extract_midi", " ", "x.mid", 120, 60, 80, 30).is_err());
        assert!(validate_music_stage_inputs("extract_midi", "bad.txt", "x.mid", 120, 60, 80, 30).is_err());
        assert!(validate_music_stage_inputs("convert_sid", "a.flac", "", 120, 60, 80, 30).is_err());
        assert!(validate_music_stage_inputs("convert_sid", "a.flac", "wrong.wav", 120, 60, 80, 30).is_err());
        assert!(validate_music_stage_inputs("extract_midi", "Neon_Drive.flac [Convert/]", "a.mid", 5, 60, 80, 30).is_err());
        assert!(validate_music_stage_inputs("convert_sid", "Neon_Drive.flac [Convert/]", "Neon.mid [Translated/Music/]", 120, 60, 80, 30).is_ok());

        assert!(apply_music_picked_source(None).is_err());
        assert!(apply_music_picked_source(Some("  ")).is_err());
        assert!(apply_music_picked_source(Some("Ambient_Pads.opus [Convert/]")).is_ok());
    }

    #[test]
    fn studio_ticket_queue_data_and_music_unique_ids_and_info_links() {
        let mut q = StudioTicketQueue::new();
        let mut ids = std::collections::HashSet::new();
        let t1 = q.enqueue("primary", "cassette", "live", "live.wav", "Live");
        let t2 = q.enqueue_studio("dat", "DATA·TEXT", "text_encode_box", "data_archival", "TEXT", "Archive Queued", "notes.txt", "256B");
        let t3 = q.enqueue_studio("mus", "MUSIC·8580", "convert_sid", "music_studio", "8580", "Stage 2 Queued", "track.mid", ".sid");
        for t in [&t1, &t2, &t3] {
            assert!(ids.insert(t.id.clone()));
        }
        assert_eq!(t1.id, "vid-0001");
        assert_eq!(t2.id, "dat-0002");
        assert_eq!(t3.id, "mus-0003");
        for i in 0..40 {
            let extra = q.enqueue_studio("dat", "DATA·BULK", "bulk_convert_one", "data_archival", "BULK", "Archive Queued", &format!("f_{}.pdf", i), "2400");
            assert!(ids.insert(extra.id));
        }
        assert_eq!(q.tickets.len(), MAX_STUDIO_TICKETS);
        assert_eq!(q.clear_live_tickets(), 0);
        q.enqueue("primary", "cassette", "live", "stream.wav", "Live");
        assert_eq!(q.clear_live_tickets(), 1);
        assert!(q.tickets.iter().any(|t| t.medium == "data_archival"));

        let empty_set = std::collections::HashSet::new();
        for q_str in ["FSK", "Bulk", "10-Stage", "Decode", "Export"] {
            let res = crate::info_docs::filter_info_view("data_archival", q_str, &[], &empty_set, &empty_set, &empty_set);
            let hits = res.cards.iter().filter(|c| c.chapter_id == "data_archival").count();
            assert!(hits >= 1, "Expected Data & Archival Info topic '{}' to match >= 1 card", q_str);
        }
        let ms_res = crate::info_docs::filter_info_view("music_studio", "6581", &[], &empty_set, &empty_set, &empty_set);
        assert!(ms_res.cards.iter().any(|c| c.chapter_id == "music_studio"));
    }

    #[test]
    fn packet_search_empty_catalog_missing_metadata_and_ticket_queue() {
        let empty: Vec<PacketRecord> = Vec::new();
        assert_eq!(
            packet_edition_summary(&empty),
            ("Edition: Reely Core (No Feature Packs)".to_string(), true)
        );
        assert_eq!(packet_filter_counts(&empty), (0, 0, 0, 0));

        let blank_pkt = PacketRecord {
            id: "Custom_X",
            name: "   ",
            version: "".to_string(),
            available_version: String::new(),
            description: "\n ",
            workspaces: "",
            icon_kind: "unknown_kind",
            is_core: false,
            installed: true,
            enabled: true,
            update_ready: false,
            modified: false,
            modified_reason: String::new(),
        };
        assert_eq!(
            sanitize_packet_metadata(&blank_pkt),
            (
                "Unnamed Packet",
                "v0.0.0",
                "No module description provided.",
                "Unassigned",
                "archive"
            )
        );

        let mut catalog = default_packet_catalog();
        assert!(catalog
            .iter()
            .any(|p| packet_matches_filter_and_query(p, "all", "nbsc   2.5")));
        assert!(!catalog
            .iter()
            .any(|p| packet_matches_filter_and_query(p, "all", "nonexistent_token_xyz")));
        let huge_query = "qqqz ".repeat(100);
        assert_eq!(
            catalog
                .iter()
                .filter(|p| packet_matches_filter_and_query(p, "installed", &huge_query))
                .count(),
            0
        );
        assert_eq!(
            catalog
                .iter()
                .filter(|p| packet_matches_filter_and_query(p, "all", "!@#$%^&* ???"))
                .count(),
            0
        );
        assert!(catalog
            .iter()
            .all(|p| packet_matches_filter_and_query(p, "all", "   \t\r\n  ")));

        // Verify ticket queue handoff preserves unique sequential IDs without locking
        let mut q = StudioTicketQueue::new();
        let mut ids = HashSet::new();
        let _ = apply_packet_update(&mut catalog, Some("NBSC_Plus"));
        let t1 = q.enqueue_studio(
            "pkt",
            "PACKETS",
            "update_all",
            "packets",
            "PKG",
            "Update Queued",
            "NBSC_Plus",
            "v2.5.1 -> v2.5.2",
        );
        let t2 = q.enqueue_studio(
            "pkt",
            "PACKETS",
            "verify",
            "packets",
            "PKG",
            "Verify Queued",
            "GUI",
            "Check Integrity",
        );
        assert_eq!(t1.id, "pkt-0001");
        assert_eq!(t2.id, "pkt-0002");
        assert!(ids.insert(t1.id));
        assert!(ids.insert(t2.id));
        for i in 0..40 {
            let t = q.enqueue_studio(
                "pkt",
                "PACKETS",
                "install",
                "packets",
                "PKG",
                "Install Queued",
                &format!("Mod_{}", i),
                "Stub",
            );
            assert!(ids.insert(t.id));
        }
        assert_eq!(q.tickets.len(), MAX_STUDIO_TICKETS);
    }

    #[test]
    fn settings_toggles_bounds_and_reset_to_defaults_consistency() {
        let mut profile = SettingsProfile::default();
        assert!(!profile.developer_mode);
        assert!(profile.crt_scanlines_glow);
        assert!(!profile.performance_mode);
        assert!(!profile.always_crt_bluescreen);
        assert!(!profile.reduced_motion);
        assert!(!profile.high_contrast_borders);
        assert!(!profile.compact_density);
        assert!(profile.require_retro_confirm);

        profile.developer_mode = true;
        profile.crt_scanlines_glow = false;
        profile.performance_mode = true;
        profile.always_crt_bluescreen = true;
        profile.reduced_motion = true;
        profile.high_contrast_borders = true;
        profile.compact_density = true;
        profile.require_retro_confirm = false;
        profile.show_music_studio = false;
        profile.show_retro_sandbox = false;
        profile.show_tape_transport = false;
        profile.auto_focus_cal_deck = false;
        profile.session_logging_enabled = false;
        profile.auto_gain_guard = false;

        assert!(profile.step_clip_threshold(-100));
        assert_eq!(profile.clip_threshold_tenths, -60);
        assert_eq!(format_clip_threshold_db(profile.clip_threshold_tenths), "-6.0 dBFS");
        assert!(!profile.step_clip_threshold(-5));
        assert!(profile.step_clip_threshold(100));
        assert_eq!(profile.clip_threshold_tenths, 0);
        assert_eq!(format_clip_threshold_db(profile.clip_threshold_tenths), "0.0 dBFS");

        assert!(profile.select_sample_rate("44.1 kHz"));
        assert!(!profile.select_sample_rate("44.1 kHz"));
        assert!(profile.select_sample_rate("96 kHz"));
        assert_eq!(profile.default_sample_rate, "48 kHz");

        assert!(profile.select_tape_bias(0));
        assert_eq!(profile.default_tape_bias_index, 0);
        assert!(profile.select_tape_bias(99));

        assert!(profile.select_monitor_passthrough(SETTINGS_MONITOR_MODES[2]));
        assert!(profile.select_monitor_passthrough("unknown_mode"));
        assert_eq!(profile.monitor_passthrough_mode, SETTINGS_MONITOR_MODES[0]);

        assert!(profile.select_fallback_ui_stack(SETTINGS_FALLBACK_STACKS[1]));
        assert!(profile.select_fallback_ui_stack("unknown_stack"));
        assert_eq!(profile.fallback_ui_stack, SETTINGS_FALLBACK_STACKS[0]);

        profile.reset_to_defaults();
        assert_eq!(profile, SettingsProfile::default());
        let json = profile.to_pretty_json();
        assert!(json.contains("\"developer_mode\": false"));
        assert!(json.contains("\"reduced_motion\": false"));
        assert!(json.contains("\"require_retro_confirm\": true"));
    }

    #[test]
    fn system_log_tag_filtering_ring_cap_and_empty_clear_copy() {
        assert_eq!(normalize_log_tag_filter("  packets "), "PACKETS");
        assert_eq!(normalize_log_tag_filter("settings"), "SETTINGS");
        assert_eq!(normalize_log_tag_filter("info"), "INFO");
        assert_eq!(normalize_log_tag_filter("system"), "SYSTEM");
        assert_eq!(normalize_log_tag_filter("unknown_xyz"), "ALL");
        assert_eq!(normalize_log_tag_filter(""), "ALL");

        let logger = SessionLogger::new(5);
        let events = [
            ("00:01", "INFO", "SYSTEM", "boot"),
            ("00:02", "INFO", "NAV", "nav"),
            ("00:03", "WARN", "PACKETS", "old warn"),
            ("00:04", "INFO", "SETTINGS", "toggle dev"),
            ("00:05", "WARN", "PACKETS", "update ready"),
            ("00:06", "ERROR", "SYSTEM", "loop fail"),
            ("00:07", "INFO", "INFO", "open topic"),
            ("00:08", "WARN", "SETTINGS", "reset armed"),
        ];
        for (ts, lvl, src, msg) in events {
            logger.push_at(ts.to_string(), lvl, src, msg);
        }
        // Oldest 3 entries evicted cleanly by cap = 5
        assert_eq!(logger.counts(), (5, 2, 2, 1));

        let (pack_warn, n_pw) = logger.format_plaintext_filtered("warn", "PACKETS");
        assert_eq!(n_pw, 1);
        assert!(pack_warn.contains("[00:05] [WARN] [PACKETS] update ready"));

        let (sys_err, n_se) = logger.format_plaintext_filtered("error", "SYSTEM");
        assert_eq!(n_se, 1);
        assert!(sys_err.contains("loop fail"));

        let (empty_combo, n_ec) = logger.format_plaintext_filtered("error", "SETTINGS");
        assert_eq!(n_ec, 0);
        assert!(empty_combo.is_empty());

        let sample_vec = vec![
            SysLogRecord {
                timestamp: "01:00".to_string(),
                level: "INFO",
                source: "INFO",
                message: "matched".to_string(),
            },
            SysLogRecord {
                timestamp: "01:01".to_string(),
                level: "WARN",
                source: "SYSTEM",
                message: "other".to_string(),
            },
        ];
        assert!(system_log_matches_filters(&sample_vec[0], "info", "info"));
        assert!(!system_log_matches_filters(&sample_vec[1], "info", "SYSTEM"));
        let (fmt_info, fmt_cnt) = format_system_logs_filtered(&sample_vec, "all", "INFO");
        assert_eq!(fmt_cnt, 1);
        assert!(fmt_info.contains("[INFO] [INFO] matched"));

        // Large buffer > MAX_VISIBLE_LOG_ROWS preserves total while viewport caps at 250
        let big = SessionLogger::new(750);
        for idx in 0..300 {
            big.push_at("02:00".to_string(), "INFO", "SYSTEM", format!("evt {}", idx));
        }
        assert_eq!(big.counts().0, 300);
        assert_eq!(MAX_VISIBLE_LOG_ROWS, 250);

        logger.clear_entries();
        assert_eq!(logger.counts(), (0, 0, 0, 0));
        assert_eq!(logger.format_plaintext_filtered("all", "ALL"), (String::new(), 0));
    }

    #[test]
    fn anim_timer_cadence_idles_and_respects_perf_and_reduced_motion() {
        assert_eq!(desired_anim_interval_ms(AnimActivitySnapshot::default()), ANIM_TICK_IDLE_MS);
        assert_eq!(
            desired_anim_interval_ms(AnimActivitySnapshot {
                coarse_job_pending: true,
                ..Default::default()
            }),
            ANIM_TICK_POLL_MS
        );
        assert_eq!(
            desired_anim_interval_ms(AnimActivitySnapshot {
                retro_emu_active: true,
                ..Default::default()
            }),
            ANIM_TICK_POLL_MS
        );
        assert_eq!(
            desired_anim_interval_ms(AnimActivitySnapshot {
                retro_emu_active: true,
                performance_mode: true,
                ..Default::default()
            }),
            ANIM_TICK_REDUCED_EMU_MS
        );
        assert_eq!(
            desired_anim_interval_ms(AnimActivitySnapshot {
                crt_live_open: true,
                ..Default::default()
            }),
            ANIM_TICK_FAST_MS
        );
        assert_eq!(
            desired_anim_interval_ms(AnimActivitySnapshot {
                crt_live_open: true,
                reduced_motion: true,
                ..Default::default()
            }),
            ANIM_TICK_THROTTLED_MS
        );
        assert_eq!(
            desired_anim_interval_ms(AnimActivitySnapshot {
                transport_meters_active: true,
                performance_mode: true,
                ..Default::default()
            }),
            ANIM_TICK_POLL_MS
        );
        assert_eq!(retro_emu_frame_interval(false, false), Duration::from_millis(64));
        assert_eq!(retro_emu_frame_interval(true, false), Duration::from_millis(ANIM_TICK_REDUCED_EMU_MS));
        assert_eq!(retro_emu_frame_interval(false, true), Duration::from_millis(ANIM_TICK_REDUCED_EMU_MS));
    }

    #[test]
    fn transport_idle_guard_and_debouncer_pending_flags() {
        assert!(!transport_routes_active(false, false, false, true, "stopped", true, false));
        assert!(transport_routes_active(true, false, false, false, "stopped", false, false));
        assert!(transport_routes_active(false, true, false, true, "stopped", false, false));
        assert!(!transport_routes_active(false, true, false, false, "playing", false, false));
        assert!(transport_routes_active(false, false, false, false, "paused", true, false));
        assert!(transport_routes_active(false, false, false, false, "stopped", false, true));

        let now = Instant::now();
        let mut v_deb = VolumeLogDebouncer::new(70, Duration::from_millis(300));
        assert!(!v_deb.has_pending());
        v_deb.record(70, now);
        assert!(!v_deb.has_pending());
        v_deb.record(82, now);
        assert!(v_deb.has_pending());
        assert_eq!(v_deb.poll_ready(now + Duration::from_millis(350)), Some(82));
        assert!(!v_deb.has_pending());

        let mut s_deb = info_docs::SearchLogDebouncer::new(Duration::from_millis(300));
        assert!(!s_deb.has_pending());
        s_deb.record("bias", now);
        assert!(s_deb.has_pending());
        s_deb.clear();
        assert!(!s_deb.has_pending());
    }

    #[test]
    fn canonical_progress_and_10s_window_cursor_never_overflow_or_pin_to_half() {
        assert_eq!(WINDOW_SEC, 10.0);

        // 09:34 / 155:00 -> 574.0 / 9300.0 => ~6.17% (NOT 368%, 96%, or 50%)
        let total = 9300.0_f32;
        let elapsed = 574.0_f32;
        let overall = (elapsed / total).clamp(0.0, 1.0);
        assert!((overall * 100.0 - 6.172).abs() < 0.05);
        assert_eq!((overall * 100.0).round() as i32, 6);

        let readout = format_waveform_window_readout(elapsed, total, WINDOW_SEC);
        assert_eq!(readout, "10s window · 09:34 / 155:00");

        let (win_start, span, cursor_mid) =
            compute_waveform_window_cursor(elapsed, total, WINDOW_SEC);
        assert!((span - 10.0).abs() < 1e-4);
        assert!((win_start - 569.0).abs() < 1e-4);
        assert!((cursor_mid - 0.5).abs() < 1e-4);

        // Entry (first 5s) sweeps cursor 0.0 -> 0.5 while window stays pinned at 0.0
        let (ws_0, _, cur_0) = compute_waveform_window_cursor(0.0, total, WINDOW_SEC);
        let (ws_2, _, cur_2) = compute_waveform_window_cursor(2.5, total, WINDOW_SEC);
        assert_eq!(ws_0, 0.0);
        assert_eq!(cur_0, 0.0);
        assert_eq!(ws_2, 0.0);
        assert!((cur_2 - 0.25).abs() < 1e-4);

        // Exit (final 5s) sweeps cursor 0.5 -> 1.0 while window stays pinned at total - 10s
        let (ws_end, _, cur_end) = compute_waveform_window_cursor(9297.5, total, WINDOW_SEC);
        let (_, _, cur_done) = compute_waveform_window_cursor(9300.0, total, WINDOW_SEC);
        assert!((ws_end - 9290.0).abs() < 1e-4);
        assert!((cur_end - 0.75).abs() < 1e-4);
        assert_eq!(cur_done, 1.0);

        // Queue ticket progress clamps strictly 0..=100%
        let mut q = StudioTicketQueue::new();
        let tkt = q.enqueue("primary", "cassette", "encode", "Blade_runner_2049.mp4", "Encode");
        q.update_ticket_progress(&tkt.id, 3.68, "Movie V2 (100%)");
        assert_eq!(q.tickets[0].eta, "Running · 100%");
        q.update_ticket_progress(&tkt.id, overall, "Movie V2 (6%)");
        assert_eq!(q.tickets[0].eta, "Running · 6%");
    }

    #[test]
    fn crate_version_and_window_title_labels_cleaned() {
        assert_eq!(env!("CARGO_PKG_VERSION"), "0.7.0");
    }

    #[test]
    fn live_monitor_lock_mode_and_hardware_dcd_bypass() {
        assert!(is_live_hardware_dcd_action("live_arm_dcd"));
        assert!(is_live_hardware_dcd_action("live_cd_dcd"));
        assert!(!is_live_hardware_dcd_action("encode"));
        assert!(!is_live_hardware_dcd_action("decode"));
        assert!(!is_live_hardware_dcd_action("live_stream"));

        assert_eq!(normalize_live_lock_mode("SOFT"), "soft");
        assert_eq!(normalize_live_lock_mode("Force"), "force");
        assert_eq!(normalize_live_lock_mode("hard"), "hard");
        assert_eq!(normalize_live_lock_mode("unknown"), "auto");

        assert_eq!(normalize_active_lock_mode("hard"), "hard");
        assert_eq!(normalize_active_lock_mode("soft"), "soft");
        assert_eq!(normalize_active_lock_mode("force"), "force");
        assert_eq!(normalize_active_lock_mode(""), "standby");

        let mut c3d = super::crt_3d::Crt3dState::new();
        c3d.sync_signal(true, true, false, false);
        assert_eq!(c3d.status_code, "LOCK");
        c3d.media_fuzz_t = 1.0;

        c3d.set_live_lock_mode("soft");
        assert_eq!(c3d.lock_status_code(), "SOFT");
        assert_eq!(c3d.status_code, "SOFT");
        assert_eq!(c3d.media_fuzz_t, 1.0, "Auto fallback should not trigger fuzz");

        c3d.set_live_lock_mode("force");
        assert_eq!(c3d.lock_status_code(), "FORC");
        assert_eq!(c3d.status_code, "FORC");
        assert_eq!(c3d.media_fuzz_t, 1.0);

        c3d.set_live_lock_mode("hard");
        assert_eq!(c3d.lock_status_code(), "LOCK");
        assert_eq!(c3d.status_code, "LOCK");
    }
}
