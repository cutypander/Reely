use std::collections::HashMap;
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError, SyncSender};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use serde_json::Value;

// ---------------------------------------------------------------------------
// Persisted Suite Settings DTO & Disk Helpers
// ---------------------------------------------------------------------------

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(default)]
pub struct SettingsProfileDto {
    pub developer_mode: bool,
    pub crt_scanlines_glow: bool,
    pub performance_mode: bool,
    pub always_crt_bluescreen: bool,
    pub reduced_motion: bool,
    pub high_contrast_borders: bool,
    pub compact_density: bool,
    pub default_sample_rate: String,
    pub default_tape_bias_index: i32,
    pub clip_threshold_tenths: i32,
    pub auto_gain_guard: bool,
    pub monitor_passthrough_mode: String,
    pub fallback_ui_stack: String,
    pub show_music_studio: bool,
    pub show_retro_sandbox: bool,
    pub show_tape_transport: bool,
    pub require_retro_confirm: bool,
    pub auto_focus_cal_deck: bool,
    pub session_logging_enabled: bool,
}

impl Default for SettingsProfileDto {
    fn default() -> Self {
        Self {
            developer_mode: false,
            crt_scanlines_glow: true,
            performance_mode: false,
            always_crt_bluescreen: false,
            reduced_motion: false,
            high_contrast_borders: false,
            compact_density: false,
            default_sample_rate: "48 kHz".to_string(),
            default_tape_bias_index: 1,
            clip_threshold_tenths: -10,
            auto_gain_guard: true,
            monitor_passthrough_mode: "Disabled (Safe Default)".to_string(),
            fallback_ui_stack: "Slint Primary -> Tkinter Fallback -> CLI".to_string(),
            show_music_studio: true,
            show_retro_sandbox: true,
            show_tape_transport: true,
            require_retro_confirm: true,
            auto_focus_cal_deck: true,
            session_logging_enabled: true,
        }
    }
}

pub fn settings_dir_for_root(reely_root: &Path) -> PathBuf {
    reely_root
        .join("Reely_Core")
        .join("User_data")
        .join("Settings and affiliate")
}

pub fn save_settings_profile_to_dir(
    settings_dir: &Path,
    dto: &SettingsProfileDto,
) -> Result<PathBuf, String> {
    std::fs::create_dir_all(settings_dir)
        .map_err(|e| format!("Failed creating settings dir '{}': {e}", settings_dir.display()))?;
    let target = settings_dir.join("slint_settings.json");
    let tmp = settings_dir.join(format!(".slint_settings.tmp.{}", std::process::id()));
    let mut json_bytes = serde_json::to_vec_pretty(dto)
        .map_err(|e| format!("Failed serializing settings JSON: {e}"))?;
    json_bytes.push(b'\n');
    std::fs::write(&tmp, &json_bytes)
        .map_err(|e| format!("Failed writing temporary settings '{}': {e}", tmp.display()))?;
    std::fs::rename(&tmp, &target).map_err(|e| {
        let _ = std::fs::remove_file(&tmp);
        format!("Failed committing settings '{}': {e}", target.display())
    })?;

    // Non-destructively mirror dev_mode into legacy gui_settings.json if present
    let gui_path = settings_dir.join("gui_settings.json");
    if gui_path.is_file() {
        if let Ok(raw) = std::fs::read_to_string(&gui_path) {
            if let Ok(Value::Object(mut obj)) = serde_json::from_str::<Value>(&raw) {
                obj.insert("dev_mode".to_string(), Value::Bool(dto.developer_mode));
                if let Ok(mut gbytes) = serde_json::to_vec_pretty(&Value::Object(obj)) {
                    gbytes.push(b'\n');
                    let gtmp = settings_dir.join(format!(".gui_settings.tmp.{}", std::process::id()));
                    if std::fs::write(&gtmp, &gbytes).is_ok() {
                        let _ = std::fs::rename(&gtmp, &gui_path);
                    }
                }
            }
        }
    }

    Ok(target)
}

pub fn load_settings_profile_from_dir(settings_dir: &Path) -> Option<SettingsProfileDto> {
    let target = settings_dir.join("slint_settings.json");
    let raw = std::fs::read_to_string(target).ok()?;
    serde_json::from_str::<SettingsProfileDto>(&raw).ok()
}

// ---------------------------------------------------------------------------
// NDJSON Commands (Rust -> Python Worker)
// ---------------------------------------------------------------------------

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct CalDeckDto {
    #[serde(default)]
    pub deck_id: String,
    pub name: String,
    pub calibrated: bool,
    pub bias_idx: i32,
    pub ceiling_hz: f32,
    pub age_days: i32,
    pub expiry_days: i32,
    #[serde(default)]
    pub hum_bump_db: f32,
    #[serde(default)]
    pub head_bump_db: f32,
    #[serde(default)]
    pub capstan: String,
    #[serde(default)]
    pub wow: String,
    #[serde(default)]
    pub noise: String,
    #[serde(default)]
    pub snr: String,
    #[serde(default)]
    pub tbc: String,
    #[serde(default)]
    pub tx_gain: String,
    #[serde(default)]
    pub squelch: String,
    #[serde(default)]
    pub hpf: String,
    #[serde(default)]
    pub wpctl: String,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq)]
pub struct CalRegistryDto {
    pub two_deck_split: bool,
    pub active_deck_name: String,
    pub playback_deck_name: String,
    pub bypassed: bool,
    pub decks: Vec<CalDeckDto>,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(tag = "cmd", rename_all = "snake_case")]
pub enum BridgeCommand {
    Handshake,
    Ping,
    DispatchTicket {
        job_id: String,
        studio: String,
        action: String,
        payload: Value,
    },
    CancelTicket {
        job_id: String,
    },
    AudioRefreshDevices,
    AudioSetRouting {
        input_route: String,
        output_route: String,
        monitor_route: String,
        monitor_enabled: bool,
        gain: f32,
    },
    TransportDcdToggle {
        enabled: bool,
        demuffle_eq: bool,
        input_route: String,
    },
    TransportRecord {
        start: bool,
        duration_sec: i32,
        input_route: String,
    },
    TransportPlay {
        state: String,
        wav_source: String,
        countdown_sec: i32,
        output_route: String,
    },
    TransportLoopbackTest {
        start: bool,
        input_route: String,
        output_route: String,
        monitor_route: String,
    },
    TransportOptical {
        action: String,
        wav_source: String,
    },
    UniversalEject {
        optical_mode: bool,
    },
    CalLoadDecks,
    CalSaveState {
        registry: CalRegistryDto,
    },
    CalPlaySweep {
        deck_label: String,
        tape_type: String,
        output_route: String,
    },
    CalRecordAndAnalyze {
        deck_label: String,
        tape_type: String,
        expiry_days: i32,
        bypassed: bool,
        input_route: String,
    },
    CalAnalyzeOfflineWav {
        wav_source: String,
        deck_label: String,
        tape_type: String,
        expiry_days: i32,
        bypassed: bool,
    },
    CalRunVirtual {
        preset: String,
        deck_label: String,
        tape_type: String,
        expiry_days: i32,
        bypassed: bool,
    },
    PacketsSetAutoUpdates {
        enabled: bool,
    },
    PacketsSetEnabled {
        packet_id: String,
        enabled: bool,
    },
    PacketsCheckUpdates,
    PacketsRescan,
    LiveVideoSetPrefs {
        performance_mode: bool,
        reduced_motion: bool,
    },
    LiveSetLockMode {
        lock_mode: String,
        idle_shutoff_sec: f32,
    },
    LiveVideoStop,
    MusicPreviewPlay {
        kind: String,
        play: bool,
        source_file: String,
        mid_file: String,
        sid_title: String,
        chip_model: String,
        voice_mode_index: i32,
        playback_sec: i32,
        output_route: String,
    },
    RetroInspectSandbox {
        source: String,
    },
    RetroInspectHardware {
        binary_path: String,
    },
    SysQuickHealth,
    SysRunSelfTest {
        full: bool,
    },
    SettingsSave {
        settings: SettingsProfileDto,
    },
    SettingsCheckShortcut,
    SettingsCreateShortcut,
    Shutdown,
}

pub fn serialize_command_ndjson(cmd: &BridgeCommand) -> Result<String, serde_json::Error> {
    let mut line = serde_json::to_string(cmd)?;
    line.push('\n');
    Ok(line)
}

// ---------------------------------------------------------------------------
// NDJSON Events (Python Worker -> Rust)
// ---------------------------------------------------------------------------

#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq)]
pub struct DspCapsDto {
    #[serde(default)]
    pub numpy: bool,
    #[serde(default)]
    pub scipy: bool,
    #[serde(default)]
    pub pil: bool,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq)]
pub struct AudioSnapshotDto {
    #[serde(default)]
    pub inputs: Vec<String>,
    #[serde(default)]
    pub outputs: Vec<String>,
    #[serde(default)]
    pub selected_input: String,
    #[serde(default)]
    pub selected_output: String,
    #[serde(default)]
    pub selected_monitor: String,
    #[serde(default)]
    pub monitor_enabled: bool,
    #[serde(default)]
    pub optical_summary: String,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq)]
pub struct PacketStatusDto {
    pub id: String,
    #[serde(default)]
    pub version: String,
    #[serde(default = "default_true")]
    pub installed: bool,
    #[serde(default = "default_true")]
    pub enabled: bool,
    #[serde(default)]
    pub is_core: bool,
}

fn default_true() -> bool {
    true
}

#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq)]
pub struct PacketsSnapshotDto {
    #[serde(default = "default_true")]
    pub auto_updates: bool,
    #[serde(default)]
    pub packets: Vec<PacketStatusDto>,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq)]
pub struct HelloPayload {
    #[serde(default)]
    pub protocol: u32,
    #[serde(default)]
    pub python_version: String,
    #[serde(default)]
    pub reely_root: String,
    #[serde(default)]
    pub settings_dir: String,
    #[serde(default)]
    pub dsp: DspCapsDto,
    #[serde(default)]
    pub audio: AudioSnapshotDto,
    #[serde(default)]
    pub decks: CalRegistryDto,
    #[serde(default)]
    pub packets: PacketsSnapshotDto,
    #[serde(default)]
    pub settings: Option<SettingsProfileDto>,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq)]
pub struct RetroSandboxInspectedDto {
    #[serde(default)]
    pub found_on_disk: bool,
    #[serde(default)]
    pub source: String,
    #[serde(default)]
    pub format: String,
    #[serde(default)]
    pub payload_type: String,
    #[serde(default)]
    pub integrity: String,
    #[serde(default)]
    pub recommended_action: String,
    #[serde(default)]
    pub can_parse_text: bool,
    #[serde(default)]
    pub can_play_sid: bool,
    #[serde(default)]
    pub can_extract_files: bool,
    #[serde(default)]
    pub can_boot_game: bool,
    #[serde(default)]
    pub can_decode_nbsc: bool,
    #[serde(default)]
    pub can_play_retro_tape: bool,
    #[serde(default)]
    pub report: String,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq)]
pub struct RetroHardwareInspectedDto {
    #[serde(default)]
    pub found_on_disk: bool,
    #[serde(default)]
    pub binary_path: String,
    #[serde(default)]
    pub system_id: String,
    #[serde(default)]
    pub detected_system: String,
    #[serde(default)]
    pub confidence: String,
    #[serde(default)]
    pub report: String,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq)]
pub struct PacketsUpdateCheckDto {
    #[serde(default)]
    pub ok: bool,
    #[serde(default)]
    pub offline: bool,
    #[serde(default)]
    pub update_available: bool,
    #[serde(default)]
    pub branch: String,
    #[serde(default)]
    pub local_sha: String,
    #[serde(default)]
    pub remote_sha: String,
    #[serde(default)]
    pub message: String,
    #[serde(default)]
    pub packets: Vec<PacketStatusDto>,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct TicketProgressPayload {
    pub job_id: String,
    pub studio: String,
    #[serde(default)]
    pub progress: f32,
    #[serde(default)]
    pub stage: String,
    #[serde(default)]
    pub log_line: String,
    #[serde(default)]
    pub tag: String,
    #[serde(default)]
    pub elapsed_sec: Option<f32>,
    #[serde(default)]
    pub total_sec: Option<f32>,
    #[serde(default)]
    pub waveform_cursor: Option<f32>,
    #[serde(default)]
    pub waveform_peaks: Vec<f32>,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct TicketTerminalPayload {
    pub job_id: String,
    pub studio: String,
    #[serde(default)]
    pub action: String,
    /// `"completed"`, `"failed"`, or `"cancelled"`
    pub state: String,
    #[serde(default)]
    pub summary: String,
    #[serde(default)]
    pub output_path: String,
    #[serde(default)]
    pub extra: Value,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct AudioRouteStatusPayload {
    #[serde(default)]
    pub ok: bool,
    #[serde(default)]
    pub blocked: bool,
    #[serde(default)]
    pub monitor_active: bool,
    #[serde(default)]
    pub message: String,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct CalEventPayload {
    pub kind: String,
    #[serde(default)]
    pub ok: bool,
    #[serde(default)]
    pub summary: String,
    #[serde(default)]
    pub deck: Option<CalDeckDto>,
    #[serde(default)]
    pub registry: Option<CalRegistryDto>,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(tag = "event", rename_all = "snake_case")]
pub enum BridgeEvent {
    Hello(HelloPayload),
    Pong {
        #[serde(default)]
        ts_ms: u64,
    },
    TicketProgress(TicketProgressPayload),
    TicketTerminal(TicketTerminalPayload),
    AudioDevices(AudioSnapshotDto),
    AudioRouteStatus(AudioRouteStatusPayload),
    DcdStatus {
        #[serde(default)]
        armed: bool,
        #[serde(default)]
        locked: bool,
        #[serde(default)]
        buffer_text: String,
        #[serde(default)]
        status_line: String,
        #[serde(default)]
        rms_level: f32,
        #[serde(default)]
        active_lock_mode: String,
    },
    DcdDecoded {
        #[serde(default)]
        kind: String,
        #[serde(default)]
        summary: String,
        #[serde(default)]
        output_path: String,
    },
    TransportEvent {
        #[serde(default)]
        kind: String,
        #[serde(default)]
        active: bool,
        #[serde(default)]
        ok: bool,
        #[serde(default)]
        summary: String,
        #[serde(default)]
        output_path: String,
    },
    CalEvent(CalEventPayload),
    PacketsSnapshot(PacketsSnapshotDto),
    PacketsUpdateCheck(PacketsUpdateCheckDto),
    LiveVideoFrame {
        #[serde(default)]
        width: u32,
        #[serde(default)]
        height: u32,
        #[serde(default)]
        frame_index: u64,
        #[serde(default)]
        fps: f32,
        #[serde(default)]
        label: String,
        #[serde(default)]
        rgb_b64: String,
    },
    LiveVideoStopped {
        #[serde(default)]
        reason: String,
    },
    MusicPreviewStatus {
        #[serde(default)]
        playing: bool,
        #[serde(default)]
        kind: String,
        #[serde(default)]
        summary: String,
    },
    RetroSandboxInspected(RetroSandboxInspectedDto),
    RetroHardwareInspected(RetroHardwareInspectedDto),
    HealthReport {
        #[serde(default)]
        ok: bool,
        #[serde(default)]
        backend_detail: String,
        #[serde(default)]
        hardware_status: String,
        #[serde(default)]
        summary: String,
    },
    SysSelfTestStep {
        #[serde(default)]
        index: usize,
        #[serde(default)]
        next_index: i32,
        #[serde(default)]
        status: String,
        #[serde(default)]
        duration_ms: String,
        #[serde(default)]
        detail: String,
        #[serde(default)]
        label: String,
        #[serde(default)]
        step_num: usize,
        #[serde(default)]
        total_steps: usize,
    },
    SysSelfTestDone {
        #[serde(default)]
        label: String,
        #[serde(default)]
        pass_count: usize,
        #[serde(default)]
        warn_count: usize,
        #[serde(default)]
        fail_count: usize,
        #[serde(default)]
        summary: String,
    },
    SettingsSaved {
        #[serde(default)]
        ok: bool,
        #[serde(default)]
        path: String,
    },
    SettingsShortcutStatus {
        #[serde(default)]
        ok: bool,
        #[serde(default)]
        exists: bool,
        #[serde(default)]
        created: bool,
        #[serde(default)]
        path: String,
        #[serde(default)]
        message: String,
    },
    WorkerLog {
        #[serde(default)]
        level: String,
        #[serde(default)]
        tag: String,
        #[serde(default)]
        message: String,
    },
    WorkerError {
        #[serde(default)]
        message: String,
    },
}

pub fn parse_bridge_event_line(line: &str) -> Result<BridgeEvent, String> {
    let trimmed = line.trim();
    if trimmed.is_empty() {
        return Err("Empty NDJSON line".to_string());
    }
    serde_json::from_str::<BridgeEvent>(trimmed)
        .map_err(|e| format!("Malformed bridge NDJSON ({e}): {trimmed}"))
}

// ---------------------------------------------------------------------------
// Fast Base64 RGB24 Frame Decoder & Non-Blocking Native OS Dialogs (`rfd`)
// ---------------------------------------------------------------------------

pub fn decode_base64_rgb(b64: &str, expected_len: usize) -> Option<Vec<u8>> {
    let bytes = b64.trim().as_bytes();
    if bytes.is_empty() {
        return None;
    }
    let mut out = Vec::with_capacity(expected_len.max((bytes.len() / 4) * 3));
    let mut buf: u32 = 0;
    let mut bits: u8 = 0;
    for &b in bytes {
        let val: u32 = match b {
            b'A'..=b'Z' => (b - b'A') as u32,
            b'a'..=b'z' => (b - b'a' + 26) as u32,
            b'0'..=b'9' => (b - b'0' + 52) as u32,
            b'+' => 62,
            b'/' => 63,
            b'=' => break,
            b' ' | b'\r' | b'\n' | b'\t' => continue,
            _ => return None,
        };
        buf = (buf << 6) | val;
        bits += 6;
        if bits >= 8 {
            bits -= 8;
            out.push(((buf >> bits) & 0xFF) as u8);
        }
    }
    if out.len() < expected_len {
        return None;
    }
    out.truncate(expected_len);
    Some(out)
}

static NATIVE_DIALOG_OPEN: AtomicBool = AtomicBool::new(false);

struct DialogOpenGuard;

impl Drop for DialogOpenGuard {
    fn drop(&mut self) {
        NATIVE_DIALOG_OPEN.store(false, Ordering::SeqCst);
    }
}

pub fn default_dialog_dir(reely_root: &Path, sub: &str) -> PathBuf {
    if !sub.is_empty() {
        let cand = reely_root.join(sub);
        if cand.is_dir() {
            return cand;
        }
        if let Some(parent) = cand.parent() {
            if parent.is_dir() {
                return parent.to_path_buf();
            }
        }
    }
    if reely_root.is_dir() {
        return reely_root.to_path_buf();
    }
    std::env::var_os("HOME")
        .map(PathBuf::from)
        .filter(|p| p.is_dir())
        .or_else(|| std::env::current_dir().ok())
        .unwrap_or_else(|| PathBuf::from("."))
}

/// Spawns a native OS file picker on a dedicated background thread so the Slint UI event loop
/// never blocks. Rapid clicks while a dialog is already open return `false` cleanly.
pub fn spawn_native_file_picker<F>(
    title: &str,
    start_dir: PathBuf,
    filter_name: &str,
    exts: &[&str],
    on_done: F,
) -> bool
where
    F: FnOnce(Option<PathBuf>) + Send + 'static,
{
    if NATIVE_DIALOG_OPEN
        .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        return false;
    }
    let title_owned = title.to_string();
    let filter_owned = filter_name.to_string();
    let exts_owned: Vec<String> = exts.iter().map(|s| (*s).to_string()).collect();

    thread::spawn(move || {
        let _guard = DialogOpenGuard;
        let mut dlg = rfd::FileDialog::new().set_title(&title_owned);
        if start_dir.is_dir() {
            dlg = dlg.set_directory(&start_dir);
        }
        if !exts_owned.is_empty() {
            let ext_refs: Vec<&str> = exts_owned.iter().map(String::as_str).collect();
            dlg = dlg.add_filter(&filter_owned, &ext_refs);
        }
        let picked = dlg.pick_file();
        on_done(picked);
    });
    true
}

/// Spawns a native OS folder picker on a dedicated background thread so the Slint UI event loop
/// never blocks. Rapid clicks while a dialog is already open return `false` cleanly.
pub fn spawn_native_folder_picker<F>(title: &str, start_dir: PathBuf, on_done: F) -> bool
where
    F: FnOnce(Option<PathBuf>) + Send + 'static,
{
    if NATIVE_DIALOG_OPEN
        .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        return false;
    }
    let title_owned = title.to_string();

    thread::spawn(move || {
        let _guard = DialogOpenGuard;
        let mut dlg = rfd::FileDialog::new().set_title(&title_owned);
        if start_dir.is_dir() {
            dlg = dlg.set_directory(&start_dir);
        }
        let picked = dlg.pick_folder();
        on_done(picked);
    });
    true
}

// ---------------------------------------------------------------------------
// Single-Active-Ticket Queue Dispatcher (Rust Owns Queue; 1 Job In-Flight)
// ---------------------------------------------------------------------------

#[derive(Clone, Debug)]
pub struct QueuedTicketSpec {
    pub studio: String,
    pub action: String,
    pub payload: Value,
}

#[derive(Default)]
pub struct SingleTicketScheduler {
    active_job_id: Option<String>,
    specs: HashMap<String, QueuedTicketSpec>,
}

impl SingleTicketScheduler {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn active_job_id(&self) -> Option<&str> {
        self.active_job_id.as_deref()
    }

    pub fn register_ticket(
        &mut self,
        job_id: impl Into<String>,
        studio: impl Into<String>,
        action: impl Into<String>,
        payload: Value,
    ) {
        self.specs.insert(
            job_id.into(),
            QueuedTicketSpec {
                studio: studio.into(),
                action: action.into(),
                payload,
            },
        );
    }

    /// Retains only specs whose IDs still exist in `StudioTicketQueue` (plus any currently in-flight ID).
    pub fn prune_stale_specs(&mut self, live_ids: &[String]) {
        let active = self.active_job_id.clone();
        self.specs.retain(|k, _| {
            active.as_deref() == Some(k.as_str()) || live_ids.iter().any(|id| id == k)
        });
    }

    /// If no ticket is currently running on the worker, pops the spec for the oldest waiting
    /// ticket in `ordered_ids` and returns a single `DispatchTicket` command.
    pub fn next_dispatch(&mut self, ordered_ids: &[String]) -> Option<BridgeCommand> {
        if self.active_job_id.is_some() {
            return None;
        }
        for id in ordered_ids {
            if let Some(spec) = self.specs.remove(id) {
                self.active_job_id = Some(id.clone());
                return Some(BridgeCommand::DispatchTicket {
                    job_id: id.clone(),
                    studio: spec.studio,
                    action: spec.action,
                    payload: spec.payload,
                });
            }
        }
        None
    }

    /// Marks `job_id` finished (`completed` / `failed` / `cancelled`) so the next queued ticket can run.
    pub fn complete_job(&mut self, job_id: &str) -> bool {
        self.specs.remove(job_id);
        if self.active_job_id.as_deref() == Some(job_id) {
            self.active_job_id = None;
            true
        } else {
            false
        }
    }

    /// Purges cancelled IDs; if the currently active ticket is among them, emits a `CancelTicket` command.
    pub fn cancel_ids(&mut self, cancelled_ids: &[String]) -> Option<BridgeCommand> {
        for id in cancelled_ids {
            self.specs.remove(id);
        }
        if let Some(active) = &self.active_job_id {
            if cancelled_ids.iter().any(|c| c == active) {
                let job_id = active.clone();
                return Some(BridgeCommand::CancelTicket { job_id });
            }
        }
        None
    }
}

// ---------------------------------------------------------------------------
// Python Runtime & Path Discovery
// ---------------------------------------------------------------------------

pub fn resolve_reely_root() -> PathBuf {
    if let Some(env_r) = std::env::var_os("REELY_ROOT") {
        let p = PathBuf::from(env_r);
        if p.join("Reely_Core").is_dir() {
            return p;
        }
        if p.join("Reely/Reely_Core").is_dir() {
            return p.join("Reely");
        }
    }
    let manifest = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let mut candidates = Vec::new();
    if let Ok(cwd) = std::env::current_dir() {
        candidates.push(cwd.clone());
        candidates.push(cwd.join("Reely"));
        if let Some(p) = cwd.parent() {
            candidates.push(p.to_path_buf());
            candidates.push(p.join("Reely"));
        }
        if let Some(p) = cwd.parent().and_then(|p| p.parent()) {
            candidates.push(p.join("Reely"));
        }
    }
    if let Ok(exe) = std::env::current_exe() {
        let mut cur = exe.parent();
        for _ in 0..5 {
            let Some(dir) = cur else { break };
            candidates.push(dir.to_path_buf());
            candidates.push(dir.join("Reely"));
            cur = dir.parent();
        }
    }
    candidates.push(manifest.join(".."));
    for c in &candidates {
        if c.join("Reely_Core").is_dir() {
            return c.clone();
        }
    }
    manifest.join("..")
}

pub fn resolve_worker_script() -> PathBuf {
    let manifest = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let mut candidates = Vec::new();
    if let Ok(exe) = std::env::current_exe() {
        let mut cur = exe.parent();
        for _ in 0..5 {
            let Some(dir) = cur else { break };
            candidates.push(dir.join("scripts/reely_ipc_worker.py"));
            candidates.push(dir.join("frontend/scripts/reely_ipc_worker.py"));
            cur = dir.parent();
        }
    }
    if let Ok(cwd) = std::env::current_dir() {
        candidates.push(cwd.join("scripts/reely_ipc_worker.py"));
        candidates.push(cwd.join("frontend/scripts/reely_ipc_worker.py"));
        candidates.push(cwd.join("Reely/frontend/scripts/reely_ipc_worker.py"));
    }
    candidates.push(manifest.join("scripts/reely_ipc_worker.py"));
    for c in candidates {
        if c.is_file() {
            return c;
        }
    }
    manifest.join("scripts/reely_ipc_worker.py")
}

fn venv_python_in(dir: &Path) -> Option<PathBuf> {
    let unix_py3 = dir.join("bin/python3");
    if unix_py3.is_file() {
        return Some(unix_py3);
    }
    let unix_py = dir.join("bin/python");
    if unix_py.is_file() {
        return Some(unix_py);
    }
    let win_py = dir.join("Scripts/python.exe");
    if win_py.is_file() {
        return Some(win_py);
    }
    None
}

pub fn resolve_python_binary(reely_root: &Path) -> PathBuf {
    if let Some(explicit) = std::env::var_os("REELY_PYTHON") {
        let p = PathBuf::from(explicit);
        if p.is_file() {
            return p;
        }
    }
    if let Some(venv) = std::env::var_os("VIRTUAL_ENV") {
        if let Some(py) = venv_python_in(&PathBuf::from(venv)) {
            return py;
        }
    }
    let mut venv_roots = vec![reely_root.join(".venv"), reely_root.join("venv")];
    if let Some(repo_root) = reely_root.parent() {
        venv_roots.push(repo_root.join(".venv"));
        venv_roots.push(repo_root.join("venv"));
    }
    for vr in venv_roots {
        if let Some(py) = venv_python_in(&vr) {
            return py;
        }
    }
    #[cfg(unix)]
    {
        let sys_py = PathBuf::from("/usr/bin/python3");
        if sys_py.is_file() {
            return sys_py;
        }
    }
    #[cfg(windows)]
    {
        PathBuf::from("python")
    }
    #[cfg(not(windows))]
    {
        PathBuf::from("python3")
    }
}

// ---------------------------------------------------------------------------
// Persistent Subprocess Handle & Clean Teardown
// ---------------------------------------------------------------------------

type WakeCallback = Arc<Mutex<Option<Box<dyn Fn() + Send + 'static>>>>;

pub struct BackendBridgeHandle {
    stdin: Mutex<Option<ChildStdin>>,
    child: Mutex<Option<Child>>,
    events_rx: Mutex<Receiver<BridgeEvent>>,
    handshake_rx: Mutex<Option<Receiver<HelloPayload>>>,
    wake_cb: WakeCallback,
    reader_join: Mutex<Option<JoinHandle<()>>>,
    stderr_join: Mutex<Option<JoinHandle<()>>>,
}

impl BackendBridgeHandle {
    pub fn spawn_default() -> Result<Self, String> {
        let reely_root = resolve_reely_root();
        let python = resolve_python_binary(&reely_root);
        let worker = resolve_worker_script();
        Self::spawn_custom(&python, &worker, &reely_root)
    }

    pub fn spawn_custom(
        python_bin: &Path,
        worker_script: &Path,
        reely_root: &Path,
    ) -> Result<Self, String> {
        if !worker_script.is_file() {
            return Err(format!(
                "IPC worker script not found at '{}'",
                worker_script.display()
            ));
        }

        let mut cmd = Command::new(python_bin);
        cmd.arg("-B")
            .arg("-u")
            .arg(worker_script)
            .env("PYTHONDONTWRITEBYTECODE", "1")
            .env("PYTHONUNBUFFERED", "1")
            .env("REELY_ROOT", reely_root)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(0x0800_0000);
        }

        let mut child = cmd.spawn().map_err(|e| {
            format!(
                "Failed spawning Python backend '{}' ({}): {}",
                python_bin.display(),
                worker_script.display(),
                e
            )
        })?;

        let stdin = child
            .stdin
            .take()
            .ok_or_else(|| "Failed capturing backend worker stdin".to_string())?;
        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| "Failed capturing backend worker stdout".to_string())?;
        let stderr = child
            .stderr
            .take()
            .ok_or_else(|| "Failed capturing backend worker stderr".to_string())?;

        let (events_tx, events_rx) = mpsc::channel::<BridgeEvent>();
        let (hello_tx, hello_rx): (SyncSender<HelloPayload>, Receiver<HelloPayload>) =
            mpsc::sync_channel(1);
        let wake_cb: WakeCallback = Arc::new(Mutex::new(None));

        let reader_tx = events_tx.clone();
        let reader_wake = wake_cb.clone();
        let reader_join = thread::spawn(move || {
            let mut hello_once = Some(hello_tx);
            let reader = BufReader::new(stdout);
            for line_res in reader.lines() {
                let Ok(line) = line_res else {
                    break;
                };
                if line.trim().is_empty() {
                    continue;
                }
                match parse_bridge_event_line(&line) {
                    Ok(BridgeEvent::Hello(hello)) => {
                        if let Some(htx) = hello_once.take() {
                            let _ = htx.try_send(hello.clone());
                        }
                        let _ = reader_tx.send(BridgeEvent::Hello(hello));
                    }
                    Ok(ev) => {
                        if reader_tx.send(ev).is_err() {
                            break;
                        }
                    }
                    Err(err_msg) => {
                        let _ = reader_tx.send(BridgeEvent::WorkerError { message: err_msg });
                    }
                }
                if let Ok(guard) = reader_wake.lock() {
                    if let Some(cb) = guard.as_ref() {
                        cb();
                    }
                }
            }
        });

        let stderr_tx = events_tx;
        let stderr_wake = wake_cb.clone();
        let stderr_join = thread::spawn(move || {
            let reader = BufReader::new(stderr);
            for line_res in reader.lines() {
                let Ok(line) = line_res else {
                    break;
                };
                let trimmed = line.trim();
                if trimmed.is_empty() {
                    continue;
                }
                let _ = stderr_tx.send(BridgeEvent::WorkerLog {
                    level: "INFO".to_string(),
                    tag: "SYSTEM".to_string(),
                    message: trimmed.to_string(),
                });
                if let Ok(guard) = stderr_wake.lock() {
                    if let Some(cb) = guard.as_ref() {
                        cb();
                    }
                }
            }
        });

        Ok(Self {
            stdin: Mutex::new(Some(stdin)),
            child: Mutex::new(Some(child)),
            events_rx: Mutex::new(events_rx),
            handshake_rx: Mutex::new(Some(hello_rx)),
            wake_cb,
            reader_join: Mutex::new(Some(reader_join)),
            stderr_join: Mutex::new(Some(stderr_join)),
        })
    }

    /// Waits up to `timeout` for the worker's initial `hello` handshake.
    /// Never panics or hangs if Python is unavailable or stalls.
    pub fn wait_for_handshake(&self, timeout: Duration) -> Result<HelloPayload, String> {
        let rx_opt = self
            .handshake_rx
            .lock()
            .ok()
            .and_then(|mut g| g.take());
        let Some(rx) = rx_opt else {
            return Err("Handshake already consumed".to_string());
        };
        match rx.recv_timeout(timeout) {
            Ok(hello) => Ok(hello),
            Err(RecvTimeoutError::Timeout) => Err(format!(
                "Backend handshake timed out after {} ms",
                timeout.as_millis()
            )),
            Err(RecvTimeoutError::Disconnected) => {
                Err("Backend worker exited before completing handshake".to_string())
            }
        }
    }

    pub fn set_wake_callback<F>(&self, cb: F)
    where
        F: Fn() + Send + 'static,
    {
        if let Ok(mut guard) = self.wake_cb.lock() {
            *guard = Some(Box::new(cb));
        }
    }

    pub fn send(&self, cmd: &BridgeCommand) -> Result<(), String> {
        let line = serialize_command_ndjson(cmd).map_err(|e| e.to_string())?;
        let mut guard = self
            .stdin
            .lock()
            .map_err(|_| "Backend stdin lock poisoned".to_string())?;
        let Some(stdin) = guard.as_mut() else {
            return Err("Backend worker stdin closed".to_string());
        };
        stdin
            .write_all(line.as_bytes())
            .and_then(|_| stdin.flush())
            .map_err(|e| format!("Failed writing to backend worker: {e}"))
    }

    pub fn drain_events(&self) -> Vec<BridgeEvent> {
        let mut out = Vec::new();
        if let Ok(rx) = self.events_rx.lock() {
            while let Ok(ev) = rx.try_recv() {
                out.push(ev);
            }
        }
        out
    }

    #[cfg(test)]
    pub fn child_pid(&self) -> Option<u32> {
        self.child
            .lock()
            .ok()
            .and_then(|g| g.as_ref().map(|c| c.id()))
    }

    /// Gracefully requests worker exit, closes stdin, and reaps (or kills after grace timeout)
    /// the child process so zero orphaned Python workers remain after Reely exits.
    pub fn shutdown(&self) {
        if let Ok(mut guard) = self.wake_cb.lock() {
            *guard = None;
        }
        if let Ok(mut guard) = self.stdin.lock() {
            if let Some(mut stdin) = guard.take() {
                if let Ok(line) = serialize_command_ndjson(&BridgeCommand::Shutdown) {
                    let _ = stdin.write_all(line.as_bytes());
                    let _ = stdin.flush();
                }
            }
        }

        if let Ok(mut child_guard) = self.child.lock() {
            if let Some(mut child) = child_guard.take() {
                let deadline = Instant::now() + Duration::from_millis(350);
                let mut exited = false;
                while Instant::now() < deadline {
                    match child.try_wait() {
                        Ok(Some(_)) => {
                            exited = true;
                            break;
                        }
                        Ok(None) => thread::sleep(Duration::from_millis(15)),
                        Err(_) => break,
                    }
                }
                if !exited {
                    let _ = child.kill();
                    let _ = child.wait();
                }
            }
        }

        if let Ok(mut rj) = self.reader_join.lock() {
            if let Some(handle) = rj.take() {
                let _ = handle.join();
            }
        }
        if let Ok(mut sj) = self.stderr_join.lock() {
            if let Some(handle) = sj.take() {
                let _ = handle.join();
            }
        }
    }
}

impl Drop for BackendBridgeHandle {
    fn drop(&mut self) {
        self.shutdown();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::fs;

    #[test]
    fn ndjson_command_and_event_serialization_roundtrip() {
        let cmd = BridgeCommand::DispatchTicket {
            job_id: "vid-0001".to_string(),
            studio: "vid".to_string(),
            action: "primary_encode".to_string(),
            payload: json!({
                "source": "clip.mp4",
                "width": 160,
                "height": 120,
                "fps": 8.5
            }),
        };
        let line = serialize_command_ndjson(&cmd).expect("serialize cmd");
        assert!(line.ends_with('\n'));
        assert_eq!(line.matches('\n').count(), 1);
        let parsed_cmd: BridgeCommand =
            serde_json::from_str(line.trim()).expect("deserialize cmd");
        assert_eq!(parsed_cmd, cmd);

        let prog_json = r#"{"event":"ticket_progress","job_id":"vid-0001","studio":"vid","progress":0.42,"stage":"Modulating","log_line":"Frame 12/28","tag":"VIDEO"}"#;
        let ev = parse_bridge_event_line(prog_json).expect("parse progress");
        match ev {
            BridgeEvent::TicketProgress(p) => {
                assert_eq!(p.job_id, "vid-0001");
                assert!((p.progress - 0.42).abs() < 1e-5);
                assert_eq!(p.stage, "Modulating");
                assert_eq!(p.tag, "VIDEO");
            }
            other => panic!("Unexpected event: {other:?}"),
        }

        let term_json = r#"{"event":"ticket_terminal","job_id":"dat-0002","studio":"dat","action":"text_decode","state":"completed","summary":"CRC32 OK","output_path":"/tmp/a.wav","extra":{"decoded_text":"HELLO"}}"#;
        match parse_bridge_event_line(term_json).expect("parse terminal") {
            BridgeEvent::TicketTerminal(t) => {
                assert_eq!(t.job_id, "dat-0002");
                assert_eq!(t.state, "completed");
                assert_eq!(t.extra["decoded_text"], "HELLO");
            }
            other => panic!("Unexpected event: {other:?}"),
        }

        assert!(parse_bridge_event_line("   ").is_err());
        assert!(parse_bridge_event_line("{not valid json").is_err());
    }

    #[test]
    fn single_active_ticket_scheduler_dispatches_strictly_one_at_a_time() {
        let mut sched = SingleTicketScheduler::new();
        let mut queue_ids = vec![
            "vid-0001".to_string(),
            "dat-0002".to_string(),
            "mus-0003".to_string(),
        ];
        sched.register_ticket("vid-0001", "vid", "primary_encode", json!({"n": 1}));
        sched.register_ticket("dat-0002", "dat", "text_encode_box", json!({"n": 2}));
        sched.register_ticket("mus-0003", "mus", "extract_midi", json!({"n": 3}));

        // First pump dispatches ONLY vid-0001
        let d1 = sched.next_dispatch(&queue_ids).expect("dispatch 1");
        assert_eq!(sched.active_job_id(), Some("vid-0001"));
        match d1 {
            BridgeCommand::DispatchTicket { job_id, .. } => assert_eq!(job_id, "vid-0001"),
            other => panic!("Expected DispatchTicket, got {other:?}"),
        }

        // Subsequent pumps while vid-0001 is active MUST return None
        assert!(sched.next_dispatch(&queue_ids).is_none());

        // Completing vid-0001 unlocks dat-0002 (and only dat-0002)
        assert!(sched.complete_job("vid-0001"));
        queue_ids.remove(0);
        assert_eq!(sched.active_job_id(), None);

        let d2 = sched.next_dispatch(&queue_ids).expect("dispatch 2");
        assert_eq!(sched.active_job_id(), Some("dat-0002"));
        match d2 {
            BridgeCommand::DispatchTicket { job_id, .. } => assert_eq!(job_id, "dat-0002"),
            other => panic!("Expected DispatchTicket, got {other:?}"),
        }
        assert!(sched.next_dispatch(&queue_ids).is_none());

        // Cancelling active dat-0002 emits CancelTicket and terminal event advances to mus-0003
        let cancel_cmd = sched
            .cancel_ids(&["dat-0002".to_string()])
            .expect("cancel active");
        assert_eq!(
            cancel_cmd,
            BridgeCommand::CancelTicket {
                job_id: "dat-0002".to_string()
            }
        );
        assert!(sched.complete_job("dat-0002"));
        queue_ids.remove(0);

        let d3 = sched.next_dispatch(&queue_ids).expect("dispatch 3");
        match d3 {
            BridgeCommand::DispatchTicket { job_id, .. } => assert_eq!(job_id, "mus-0003"),
            other => panic!("Expected DispatchTicket, got {other:?}"),
        }
    }

    #[test]
    fn handshake_timeout_and_subprocess_teardown_leave_no_orphans() {
        let reely_root = resolve_reely_root();
        let py = resolve_python_binary(&reely_root);
        let tmp_dir = std::env::temp_dir().join(format!(
            "reely_bridge_test_{}_{}",
            std::process::id(),
            Instant::now().elapsed().as_nanos()
        ));
        fs::create_dir_all(&tmp_dir).unwrap();

        // 1. Slow/silent worker triggers clean handshake timeout and clean kill on Drop
        let silent_script = tmp_dir.join("silent_worker.py");
        fs::write(
            &silent_script,
            "import time, sys\ntime.sleep(30)\n",
        )
        .unwrap();

        let slow_bridge =
            BackendBridgeHandle::spawn_custom(&py, &silent_script, &reely_root).expect("spawn slow");
        let slow_pid = slow_bridge.child_pid().expect("child pid");
        assert!(slow_pid > 0);
        let hs_res = slow_bridge.wait_for_handshake(Duration::from_millis(120));
        assert!(hs_res.is_err(), "Expected clean handshake timeout");
        slow_bridge.shutdown();
        #[cfg(unix)]
        {
            let proc_path = PathBuf::from(format!("/proc/{slow_pid}"));
            assert!(
                !proc_path.exists(),
                "Expected slow worker PID {slow_pid} to be reaped cleanly"
            );
        }

        // 2. Real Reely IPC worker completes handshake, runs a ticket, and exits cleanly
        let real_worker = resolve_worker_script();
        let bridge =
            BackendBridgeHandle::spawn_custom(&py, &real_worker, &reely_root).expect("spawn real");
        let real_pid = bridge.child_pid().expect("real worker pid");
        let hello = bridge
            .wait_for_handshake(Duration::from_millis(3500))
            .expect("real worker handshake");
        assert!(hello.protocol >= 2, "Expected Pass 2+ IPC protocol, got {}", hello.protocol);
        assert!(!hello.python_version.is_empty());

        // Dispatch a missing-source ticket and verify clean failed terminal state (no crash)
        bridge
            .send(&BridgeCommand::DispatchTicket {
                job_id: "vid-9999".to_string(),
                studio: "vid".to_string(),
                action: "primary_encode".to_string(),
                payload: json!({"source": "__nonexistent_pass1_test_clip__.mp4"}),
            })
            .expect("send ticket");

        let deadline = Instant::now() + Duration::from_millis(2500);
        let mut got_terminal = false;
        while Instant::now() < deadline && !got_terminal {
            for ev in bridge.drain_events() {
                if let BridgeEvent::TicketTerminal(term) = ev {
                    if term.job_id == "vid-9999" {
                        assert_eq!(term.state, "failed");
                        assert!(term.summary.contains("not found"));
                        got_terminal = true;
                    }
                }
            }
            if !got_terminal {
                thread::sleep(Duration::from_millis(20));
            }
        }
        assert!(got_terminal, "Expected terminal event for vid-9999");

        // 3. Dispatch a real FSK text encode followed sequentially by FSK text decode via SingleTicketScheduler
        let mut sched = SingleTicketScheduler::new();
        let mut q_ids = vec!["dat-0101".to_string(), "dat-0102".to_string()];
        let test_doc = format!("pass1_bridge_note_{}.txt", std::process::id());
        sched.register_ticket(
            "dat-0101",
            "dat",
            "text_encode_box",
            json!({
                "doc_name": test_doc,
                "text_body": "REELY PASS 1 IPC BRIDGE ROUNDTRIP OK",
                "block_size": 256
            }),
        );
        let cmd1 = sched.next_dispatch(&q_ids).expect("dispatch dat-0101");
        assert!(sched.next_dispatch(&q_ids).is_none());
        bridge.send(&cmd1).expect("send dat-0101");

        let mut encoded_wav_path = String::new();
        let dl1 = Instant::now() + Duration::from_millis(5000);
        while Instant::now() < dl1 && encoded_wav_path.is_empty() {
            for ev in bridge.drain_events() {
                if let BridgeEvent::TicketTerminal(term) = ev {
                    if term.job_id == "dat-0101" {
                        assert_eq!(term.state, "completed", "dat-0101 failed: {}", term.summary);
                        encoded_wav_path = term.output_path.clone();
                        assert!(sched.complete_job("dat-0101"));
                        q_ids.remove(0);
                    }
                }
            }
            if encoded_wav_path.is_empty() {
                thread::sleep(Duration::from_millis(20));
            }
        }
        assert!(
            !encoded_wav_path.is_empty() && Path::new(&encoded_wav_path).is_file(),
            "Expected real FSK WAV output file"
        );

        sched.register_ticket(
            "dat-0102",
            "dat",
            "text_decode",
            json!({
                "source": encoded_wav_path,
            }),
        );
        let cmd2 = sched.next_dispatch(&q_ids).expect("dispatch dat-0102");
        bridge.send(&cmd2).expect("send dat-0102");

        let mut decoded_ok = false;
        let dl2 = Instant::now() + Duration::from_millis(5000);
        while Instant::now() < dl2 && !decoded_ok {
            for ev in bridge.drain_events() {
                if let BridgeEvent::TicketTerminal(term) = ev {
                    if term.job_id == "dat-0102" {
                        assert_eq!(term.state, "completed", "dat-0102 failed: {}", term.summary);
                        let txt = term.extra["decoded_text"].as_str().unwrap_or("");
                        assert!(txt.contains("REELY PASS 1 IPC BRIDGE ROUNDTRIP OK"));
                        assert!(sched.complete_job("dat-0102"));
                        decoded_ok = true;
                    }
                }
            }
            if !decoded_ok {
                thread::sleep(Duration::from_millis(20));
            }
        }
        assert!(decoded_ok, "Expected real FSK text decode completion");
        let _ = fs::remove_file(&encoded_wav_path);

        drop(bridge);
        #[cfg(unix)]
        {
            let proc_path = PathBuf::from(format!("/proc/{real_pid}"));
            assert!(
                !proc_path.exists(),
                "Expected real worker PID {real_pid} to exit with zero orphans"
            );
        }

        let _ = fs::remove_dir_all(&tmp_dir);
    }

    #[test]
    fn settings_persistence_roundtrip_disk_and_ndjson() {
        let tmp_dir = std::env::temp_dir().join(format!(
            "reely_settings_rt_{}_{}",
            std::process::id(),
            Instant::now().elapsed().as_nanos()
        ));
        fs::create_dir_all(&tmp_dir).unwrap();

        // Seed legacy gui_settings.json to verify non-destructive dev_mode mirroring
        let legacy_gui = tmp_dir.join("gui_settings.json");
        fs::write(&legacy_gui, "{\n  \"theme\": \"obsidian\",\n  \"dev_mode\": false\n}\n").unwrap();

        let custom = SettingsProfileDto {
            developer_mode: true,
            crt_scanlines_glow: false,
            performance_mode: true,
            always_crt_bluescreen: true,
            reduced_motion: true,
            high_contrast_borders: true,
            compact_density: true,
            default_sample_rate: "44.1 kHz".to_string(),
            default_tape_bias_index: 2,
            clip_threshold_tenths: -24,
            auto_gain_guard: false,
            monitor_passthrough_mode: "Remember Last Session Route".to_string(),
            fallback_ui_stack: "Slint Primary -> CLI Only".to_string(),
            show_music_studio: false,
            show_retro_sandbox: true,
            show_tape_transport: false,
            require_retro_confirm: false,
            auto_focus_cal_deck: false,
            session_logging_enabled: false,
        };

        let saved_path = save_settings_profile_to_dir(&tmp_dir, &custom).expect("save settings");
        assert!(saved_path.is_file());
        let loaded = load_settings_profile_from_dir(&tmp_dir).expect("load settings");
        assert_eq!(loaded, custom);

        // Verify legacy gui_settings.json kept existing keys and mirrored dev_mode=true
        let g_val: Value =
            serde_json::from_str(&fs::read_to_string(&legacy_gui).unwrap()).unwrap();
        assert_eq!(g_val["theme"], "obsidian");
        assert_eq!(g_val["dev_mode"], true);

        // Verify NDJSON command & event round-trip
        let cmd = BridgeCommand::SettingsSave {
            settings: custom.clone(),
        };
        let line = serialize_command_ndjson(&cmd).expect("serialize settings_save");
        let parsed: BridgeCommand = serde_json::from_str(line.trim()).expect("parse settings_save");
        assert_eq!(parsed, cmd);

        let ev_line = format!(
            r#"{{"event":"settings_saved","ok":true,"path":"{}"}}"#,
            saved_path.display()
        );
        match parse_bridge_event_line(&ev_line).expect("parse settings_saved") {
            BridgeEvent::SettingsSaved { ok, path } => {
                assert!(ok);
                assert_eq!(Path::new(&path), saved_path.as_path());
            }
            other => panic!("Unexpected event: {other:?}"),
        }

        let _ = fs::remove_dir_all(&tmp_dir);
    }

    #[test]
    fn packet_update_check_ipc_roundtrip() {
        let cmd = BridgeCommand::PacketsCheckUpdates;
        let line = serialize_command_ndjson(&cmd).expect("serialize packets_check_updates");
        assert_eq!(line.trim(), r#"{"cmd":"packets_check_updates"}"#);
        let parsed_cmd: BridgeCommand = serde_json::from_str(line.trim()).unwrap();
        assert_eq!(parsed_cmd, BridgeCommand::PacketsCheckUpdates);

        let upd_json = r#"{"event":"packets_update_check","ok":true,"offline":false,"update_available":true,"branch":"main","local_sha":"7a4c9e2","remote_sha":"9f1b2d0","message":"1 upstream commit available on main","packets":[{"id":"NBSC_Plus","version":"v1.4.2","installed":true,"enabled":true,"is_core":false}]}"#;
        match parse_bridge_event_line(upd_json).expect("parse packets_update_check") {
            BridgeEvent::PacketsUpdateCheck(dto) => {
                assert!(dto.ok);
                assert!(!dto.offline);
                assert!(dto.update_available);
                assert_eq!(dto.branch, "main");
                assert_eq!(dto.packets.len(), 1);
                assert_eq!(dto.packets[0].id, "NBSC_Plus");
            }
            other => panic!("Unexpected event: {other:?}"),
        }

        // Also verify real Python worker responds cleanly to PacketsCheckUpdates
        let reely_root = resolve_reely_root();
        let py = resolve_python_binary(&reely_root);
        let worker = resolve_worker_script();
        let bridge =
            BackendBridgeHandle::spawn_custom(&py, &worker, &reely_root).expect("spawn worker");
        let hello = bridge
            .wait_for_handshake(Duration::from_millis(3500))
            .expect("handshake");
        assert!(
            hello.packets.packets.len() >= 6,
            "Expected >= 6 real packets from PacketRegistry snapshot, got {:?}",
            hello.packets.packets
        );
        bridge
            .send(&BridgeCommand::PacketsCheckUpdates)
            .expect("send PacketsCheckUpdates");

        let deadline = Instant::now() + Duration::from_millis(6000);
        let mut got_check = false;
        while Instant::now() < deadline && !got_check {
            for ev in bridge.drain_events() {
                if let BridgeEvent::PacketsUpdateCheck(chk) = ev {
                    assert!(!chk.message.is_empty());
                    assert!(!chk.branch.is_empty());
                    assert!(
                        chk.packets.len() >= 6,
                        "Expected >= 6 real packets after update check, got {:?}",
                        chk.packets
                    );
                    got_check = true;
                }
            }
            if !got_check {
                thread::sleep(Duration::from_millis(25));
            }
        }
        assert!(got_check, "Expected real PacketsUpdateCheck response from worker");
    }

    #[test]
    fn ticket_progress_payload_parses_canonical_and_legacy_shapes() {
        let legacy_json =
            r#"{"event":"ticket_progress","job_id":"vid-0001","studio":"vid","progress":0.42,"stage":"Stage"}"#;
        match parse_bridge_event_line(legacy_json).expect("legacy parse") {
            BridgeEvent::TicketProgress(p) => {
                assert_eq!(p.job_id, "vid-0001");
                assert!((p.progress - 0.42).abs() < 1e-5);
                assert!(p.elapsed_sec.is_none());
                assert!(p.total_sec.is_none());
                assert!(p.waveform_cursor.is_none());
                assert!(p.waveform_peaks.is_empty());
            }
            other => panic!("Unexpected event: {other:?}"),
        }

        let canonical_json = r#"{"event":"ticket_progress","job_id":"vid-0002","studio":"vid","progress":0.062,"stage":"Movie V2 (6%)","tag":"NBSC","elapsed_sec":574.0,"total_sec":9300.0,"waveform_cursor":0.5,"waveform_peaks":[0.0,0.25,0.8]}"#;
        match parse_bridge_event_line(canonical_json).expect("canonical parse") {
            BridgeEvent::TicketProgress(p) => {
                assert_eq!(p.stage, "Movie V2 (6%)");
                assert_eq!(p.elapsed_sec, Some(574.0));
                assert_eq!(p.total_sec, Some(9300.0));
                assert_eq!(p.waveform_cursor, Some(0.5));
                assert_eq!(p.waveform_peaks, vec![0.0, 0.25, 0.8]);
            }
            other => panic!("Unexpected event: {other:?}"),
        }
    }

    #[test]
    fn retro_header_inspection_ipc_parses_real_disk_bytes() {
        let reely_root = resolve_reely_root();
        let py = resolve_python_binary(&reely_root);
        let worker = resolve_worker_script();
        let tmp_dir = std::env::temp_dir().join(format!(
            "reely_retro_ipc_{}_{}",
            std::process::id(),
            Instant::now().elapsed().as_nanos()
        ));
        fs::create_dir_all(&tmp_dir).unwrap();

        // 1. Craft a real PSID v2 header on disk (124-byte header + minimal C64 payload)
        let sid_path = tmp_dir.join("pass2_probe.sid");
        let mut sid_bytes = vec![0u8; 140];
        sid_bytes[0..4].copy_from_slice(b"PSID");
        sid_bytes[4..6].copy_from_slice(&2u16.to_be_bytes()); // v2
        sid_bytes[6..8].copy_from_slice(&0x007Cu16.to_be_bytes()); // dataOffset
        sid_bytes[8..10].copy_from_slice(&0x1000u16.to_be_bytes()); // loadAddress
        sid_bytes[10..12].copy_from_slice(&0x1000u16.to_be_bytes()); // initAddress
        sid_bytes[12..14].copy_from_slice(&0x1003u16.to_be_bytes()); // playAddress
        sid_bytes[14..16].copy_from_slice(&1u16.to_be_bytes()); // songs
        sid_bytes[16..18].copy_from_slice(&1u16.to_be_bytes()); // startSong
        sid_bytes[124] = 0x60; // RTS
        fs::write(&sid_path, &sid_bytes).unwrap();

        // 2. Craft a real Commodore 64 .prg binary on disk ($0801 BASIC load address + SYS stub)
        let prg_path = tmp_dir.join("pass2_demo.prg");
        let prg_bytes: Vec<u8> = vec![
            0x01, 0x08, // Load address $0801 (little-endian)
            0x0B, 0x08, 0x0A, 0x00, 0x9E, b'2', b'0', b'6', b'1', 0x00, 0x00, 0x00, 0x60,
        ];
        fs::write(&prg_path, &prg_bytes).unwrap();

        let bridge =
            BackendBridgeHandle::spawn_custom(&py, &worker, &reely_root).expect("spawn worker");
        let _ = bridge
            .wait_for_handshake(Duration::from_millis(3500))
            .expect("handshake");

        // Inspect real .sid in Mystery Sandbox + real .prg in Hardware Inspector + nonexistent file
        bridge
            .send(&BridgeCommand::RetroInspectSandbox {
                source: sid_path.to_string_lossy().to_string(),
            })
            .unwrap();
        bridge
            .send(&BridgeCommand::RetroInspectHardware {
                binary_path: prg_path.to_string_lossy().to_string(),
            })
            .unwrap();
        bridge
            .send(&BridgeCommand::RetroInspectSandbox {
                source: "__virtual_demo_only_not_on_disk__.wav".to_string(),
            })
            .unwrap();

        let deadline = Instant::now() + Duration::from_millis(4000);
        let mut got_sid = false;
        let mut got_prg = false;
        let mut got_virtual = false;
        while Instant::now() < deadline && !(got_sid && got_prg && got_virtual) {
            for ev in bridge.drain_events() {
                match ev {
                    BridgeEvent::RetroSandboxInspected(dto) => {
                        if dto.source.contains("pass2_probe.sid") {
                            assert!(dto.found_on_disk);
                            assert!(dto.can_play_sid);
                            assert_eq!(dto.recommended_action, "play_sid");
                            assert!(
                                dto.report.contains("50 53 49 44"),
                                "Expected real PSID hex slice in report: {}",
                                dto.report
                            );
                            got_sid = true;
                        } else if dto.source.contains("__virtual_demo_only_not_on_disk__") {
                            assert!(!dto.found_on_disk);
                            got_virtual = true;
                        }
                    }
                    BridgeEvent::RetroHardwareInspected(hw) => {
                        if hw.binary_path.contains("pass2_demo.prg") {
                            assert!(hw.found_on_disk);
                            assert_eq!(hw.system_id, "c64");
                            assert!(
                                hw.report.contains("01 08 0B 08"),
                                "Expected real $0801 magic bytes in report: {}",
                                hw.report
                            );
                            got_prg = true;
                        }
                    }
                    _ => {}
                }
            }
            if !(got_sid && got_prg && got_virtual) {
                thread::sleep(Duration::from_millis(20));
            }
        }
        assert!(got_sid, "Expected byte-level SID sandbox inspection");
        assert!(got_prg, "Expected byte-level C64 PRG hardware inspection");
        assert!(got_virtual, "Expected found_on_disk=false for virtual path");

        // Also quick sanity check for base64 RGB24 decoder
        let rgb = decode_base64_rgb("AQIDBAUG", 6).expect("decode 2px RGB24");
        assert_eq!(rgb, vec![1, 2, 3, 4, 5, 6]);

        let _ = fs::remove_dir_all(&tmp_dir);
    }

    #[test]
    fn live_lock_mode_ndjson_roundtrip() {
        let cmd = BridgeCommand::LiveSetLockMode {
            lock_mode: "soft".to_string(),
            idle_shutoff_sec: 30.0,
        };
        let encoded = serde_json::to_string(&cmd).expect("serialize LiveSetLockMode");
        let parsed_val: Value = serde_json::from_str(&encoded).expect("parse cmd JSON");
        assert_eq!(parsed_val["cmd"], "live_set_lock_mode");
        assert_eq!(parsed_val["lock_mode"], "soft");
        assert_eq!(parsed_val["idle_shutoff_sec"], 30.0);

        let ev_with_mode: BridgeEvent = serde_json::from_str(
            r#"{"event":"dcd_status","armed":true,"locked":true,"buffer_text":"SYNC ~1.2s","status_line":"LOCKED","rms_level":0.5,"active_lock_mode":"force"}"#,
        )
        .expect("parse dcd_status with active_lock_mode");
        match ev_with_mode {
            BridgeEvent::DcdStatus {
                armed,
                locked,
                active_lock_mode,
                ..
            } => {
                assert!(armed);
                assert!(locked);
                assert_eq!(active_lock_mode, "force");
            }
            other => panic!("unexpected event variant: {:?}", other),
        }

        let ev_without_mode: BridgeEvent = serde_json::from_str(
            r#"{"event":"dcd_status","armed":true,"locked":false,"buffer_text":"ARMED","status_line":"WAIT","rms_level":0.0}"#,
        )
        .expect("parse legacy dcd_status without active_lock_mode");
        match ev_without_mode {
            BridgeEvent::DcdStatus {
                active_lock_mode, ..
            } => assert_eq!(active_lock_mode, ""),
            other => panic!("unexpected event variant: {:?}", other),
        }
    }

    #[test]
    fn settings_shortcut_ndjson_roundtrip() {
        let chk = serialize_command_ndjson(&BridgeCommand::SettingsCheckShortcut).expect("serialize check");
        let chk_v: Value = serde_json::from_str(chk.trim()).expect("parse check json");
        assert_eq!(chk_v["cmd"], "settings_check_shortcut");

        let mk = serialize_command_ndjson(&BridgeCommand::SettingsCreateShortcut).expect("serialize create");
        let mk_v: Value = serde_json::from_str(mk.trim()).expect("parse create json");
        assert_eq!(mk_v["cmd"], "settings_create_shortcut");

        let ev = parse_bridge_event_line(
            r#"{"event":"settings_shortcut_status","ok":true,"exists":true,"created":true,"path":"C:\\Users\\Demo\\Desktop\\Reely.lnk","message":"Windows desktop shortcut created"}"#,
        )
        .expect("parse settings_shortcut_status");
        match ev {
            BridgeEvent::SettingsShortcutStatus {
                ok,
                exists,
                created,
                path,
                message,
            } => {
                assert!(ok);
                assert!(exists);
                assert!(created);
                assert!(path.ends_with("Reely.lnk"));
                assert!(message.contains("created"));
            }
            other => panic!("unexpected event: {:?}", other),
        }
    }
}
