use slint::{Image, Rgba8Pixel, SharedPixelBuffer};
use std::collections::HashSet;
use std::fs::{self, File};
use std::io::{Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::time::SystemTime;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum CassetteTier {
    Calibration,
    CorruptGrey,
    FreshYellow,
    MidBlue,
    OldRed,
}

impl CassetteTier {
    pub fn as_u8(self) -> u8 {
        match self {
            CassetteTier::Calibration => 0,
            CassetteTier::CorruptGrey => 1,
            CassetteTier::FreshYellow => 2,
            CassetteTier::MidBlue => 3,
            CassetteTier::OldRed => 4,
        }
    }

    pub fn meta_badge(self, age_days: Option<u64>) -> String {
        match self {
            CassetteTier::Calibration => "320x240 · Built-In Calibration Feed".to_string(),
            CassetteTier::CorruptGrey => "CORRUPT / INVALID WAV".to_string(),
            CassetteTier::FreshYellow => match age_days {
                Some(0) => "Fresh (<24h)".to_string(),
                Some(d) => format!("Fresh ({}d ago)", d),
                None => "Fresh WAV".to_string(),
            },
            CassetteTier::MidBlue => match age_days {
                Some(d) => format!("Archived ({}d ago)", d),
                None => "Export WAV".to_string(),
            },
            CassetteTier::OldRed => match age_days {
                Some(d) => format!("Aged ({}d ago)", d),
                None => "Aged WAV".to_string(),
            },
        }
    }
}

/// Deterministic FNV-1a hash of cassette filename so per-tape visual variation persists across sessions.
pub fn stable_tape_hash(name: &str) -> u32 {
    let mut h: u32 = 0x811c_9dc5;
    for b in name.bytes() {
        h ^= b as u32;
        h = h.wrapping_mul(0x0100_0193);
    }
    h
}

/// Lightweight RIFF/WAVE header & chunk readability verification (avoids reading full PCM payloads).
pub fn validate_wav_file(path: &Path) -> bool {
    let Ok(mut file) = File::open(path) else {
        return false;
    };
    let Ok(meta) = file.metadata() else {
        return false;
    };
    let file_len = meta.len();
    if file_len < 44 {
        return false;
    }

    let mut hdr = [0u8; 12];
    if file.read_exact(&mut hdr).is_err() {
        return false;
    }
    if &hdr[0..4] != b"RIFF" || &hdr[8..12] != b"WAVE" {
        return false;
    }
    let riff_size = u32::from_le_bytes([hdr[4], hdr[5], hdr[6], hdr[7]]);
    if riff_size < 36 {
        return false;
    }

    let mut pos = 12u64;
    let mut has_fmt = false;
    let mut has_data = false;

    for _ in 0..32 {
        if pos + 8 > file_len {
            break;
        }
        let mut ch = [0u8; 8];
        if file.read_exact(&mut ch).is_err() {
            return false;
        }
        let id = &ch[0..4];
        let csize = u32::from_le_bytes([ch[4], ch[5], ch[6], ch[7]]);
        let payload_start = pos + 8;

        if id == b"fmt " {
            if csize < 16 || payload_start.saturating_add(csize as u64) > file_len {
                return false;
            }
            let mut fmt_buf = [0u8; 16];
            if file.read_exact(&mut fmt_buf).is_err() {
                return false;
            }
            let audio_fmt = u16::from_le_bytes([fmt_buf[0], fmt_buf[1]]);
            let channels = u16::from_le_bytes([fmt_buf[2], fmt_buf[3]]);
            let sample_rate = u32::from_le_bytes([fmt_buf[4], fmt_buf[5], fmt_buf[6], fmt_buf[7]]);
            let block_align = u16::from_le_bytes([fmt_buf[12], fmt_buf[13]]);
            let bits_per_sample = u16::from_le_bytes([fmt_buf[14], fmt_buf[15]]);
            if audio_fmt == 0
                || !(1..=32).contains(&channels)
                || !(1000..=384_000).contains(&sample_rate)
                || block_align == 0
                || (audio_fmt == 1 && bits_per_sample < 8)
            {
                return false;
            }
            has_fmt = true;
        } else if id == b"data" {
            if csize == 0 {
                return false;
            }
            let avail = file_len.saturating_sub(payload_start);
            if avail == 0 || (csize != 0xFFFF_FFFF && (csize as u64) > avail) {
                return false;
            }
            let to_read = avail.min(64) as usize;
            let mut probe = [0u8; 64];
            if file.read(&mut probe[..to_read]).unwrap_or(0) == 0 {
                return false;
            }
            has_data = true;
        }

        if has_fmt && has_data {
            return true;
        }

        let pad = (csize as u64) & 1;
        let Some(next_pos) = payload_start
            .checked_add(csize as u64)
            .and_then(|p| p.checked_add(pad))
        else {
            break;
        };
        if next_pos > file_len || file.seek(SeekFrom::Start(next_pos)).is_err() {
            break;
        }
        pos = next_pos;
    }

    has_fmt && has_data
}

pub fn classify_wav_age_health(valid_wav: bool, age_days: Option<u64>) -> CassetteTier {
    if !valid_wav {
        return CassetteTier::CorruptGrey;
    }
    match age_days {
        Some(d) if d < 3 => CassetteTier::FreshYellow,
        Some(d) if d <= 30 => CassetteTier::MidBlue,
        Some(_) => CassetteTier::OldRed,
        None => CassetteTier::MidBlue,
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ShelfCassette {
    pub name: String,
    pub spine_label: String,
    pub wav_path: PathBuf,
    pub size_kb: u64,
    pub thumb_path: Option<PathBuf>,
    pub test_mode: Option<i32>,
    pub tier: CassetteTier,
    pub age_days: Option<u64>,
    pub variant_hash: u32,
}

pub fn builtin_calibration_cassettes() -> Vec<ShelfCassette> {
    vec![
        ShelfCassette {
            name: "CAL-RES · Resolution & Aspect (320x240)".to_string(),
            spine_label: "CAL-RES".to_string(),
            wav_path: PathBuf::from("__builtin__/cal_res"),
            size_kb: 0,
            thumb_path: None,
            test_mode: Some(1),
            tier: CassetteTier::Calibration,
            age_days: None,
            variant_hash: stable_tape_hash("CAL-RES"),
        },
        ShelfCassette {
            name: "CAL-BARS · SMPTE Color Bars & Sweep".to_string(),
            spine_label: "CAL-BARS".to_string(),
            wav_path: PathBuf::from("__builtin__/cal_bars"),
            size_kb: 0,
            thumb_path: None,
            test_mode: Some(2),
            tier: CassetteTier::Calibration,
            age_days: None,
            variant_hash: stable_tape_hash("CAL-BARS"),
        },
        ShelfCassette {
            name: "CAL-MOTION · NBSC+ Carrier Motion".to_string(),
            spine_label: "CAL-MOTION".to_string(),
            wav_path: PathBuf::from("__builtin__/cal_motion"),
            size_kb: 0,
            thumb_path: None,
            test_mode: Some(3),
            tier: CassetteTier::Calibration,
            age_days: None,
            variant_hash: stable_tape_hash("CAL-MOTION"),
        },
    ]
}

pub fn default_export_roots() -> Vec<PathBuf> {
    let manifest = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let mut candidates: Vec<PathBuf> = Vec::new();

    if let Some(env_root) = std::env::var_os("REELY_ROOT") {
        let r = PathBuf::from(env_root);
        candidates.push(r.join("Export"));
        candidates.push(r.join("Reely/Export"));
        candidates.push(r.join("export"));
    }

    if let Ok(cwd) = std::env::current_dir() {
        let mut cur: Option<&Path> = Some(cwd.as_path());
        for _ in 0..4 {
            let Some(dir) = cur else { break };
            candidates.push(dir.join("Reely/Export"));
            candidates.push(dir.join("Export"));
            candidates.push(dir.join("export"));
            cur = dir.parent();
        }
    }

    if let Ok(exe) = std::env::current_exe() {
        let mut cur = exe.parent();
        for _ in 0..5 {
            let Some(dir) = cur else { break };
            candidates.push(dir.join("Reely/Export"));
            candidates.push(dir.join("Export"));
            candidates.push(dir.join("export"));
            cur = dir.parent();
        }
    }

    candidates.extend([
        manifest.join("../Export"),
        manifest.join("Export"),
    ]);

    let mut seen = HashSet::new();
    let mut roots = Vec::new();
    for c in candidates {
        if c.is_dir() {
            let key = fs::canonicalize(&c).unwrap_or_else(|_| c.clone());
            if seen.insert(key) {
                roots.push(c);
            }
        }
    }
    roots
}

/// Returns true for standard `.wav` files as well as Reely vault-tagged cassette audio files
/// (e.g. `clip.wav.NBSC_plus.t4.vfr17.4fps...vbi`), while excluding sidecar previews/JSON.
pub fn is_cassette_wav_filename(file_name: &str) -> bool {
    if strip_sidecar_suffix(file_name).is_some() {
        return false;
    }
    let lower = file_name.to_ascii_lowercase();
    if lower.ends_with(".wav") {
        return true;
    }
    if let Some(pos) = lower.find(".wav.") {
        let tail = &lower[pos + 4..];
        let non_audio_sidecar = [
            ".png", ".jpg", ".jpeg", ".bmp", ".json", ".txt", ".md", ".mp4", ".mkv", ".cue", ".log",
        ]
        .iter()
        .any(|ext| tail.ends_with(ext));
        return tail.len() > 1 && !non_audio_sidecar;
    }
    false
}

/// Extracts the clean base stem before `.wav` (handling both `foo.wav` and `foo.wav.NBSC_plus.*`).
pub fn wav_base_stem(file_name: &str) -> &str {
    let lower = file_name.to_ascii_lowercase();
    if let Some(pos) = lower.find(".wav") {
        if pos > 0 {
            return &file_name[..pos];
        }
    }
    Path::new(file_name)
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("cassette")
}

fn collect_files_rec(dir: &Path, out: &mut Vec<PathBuf>) {
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let p = entry.path();
        if let Some(name) = p.file_name().and_then(|s| s.to_str()) {
            if name.starts_with('.') {
                continue;
            }
        }
        if p.is_dir() {
            collect_files_rec(&p, out);
        } else if p.is_file() {
            out.push(p);
        }
    }
}

fn strip_sidecar_suffix(file_name: &str) -> Option<(&str, bool)> {
    let lower = file_name.to_ascii_lowercase();
    for suffix in [".thumb.png", ".preview.png"] {
        if lower.ends_with(suffix) {
            return Some((&file_name[..file_name.len() - suffix.len()], false));
        }
    }
    for suffix in [".meta.json", ".reely.json"] {
        if lower.ends_with(suffix) {
            return Some((&file_name[..file_name.len() - suffix.len()], true));
        }
    }
    None
}

fn meta_references_missing_mp4(meta_path: &Path) -> bool {
    let Ok(raw) = fs::read_to_string(meta_path) else {
        return false;
    };
    for key in ["\"source_mp4\"", "\"mp4_path\"", "\"source\""] {
        if let Some(pos) = raw.find(key) {
            let rest = &raw[pos + key.len()..];
            if let Some(colon) = rest.find(':') {
                let after = rest[colon + 1..].trim_start();
                if let Some(stripped) = after.strip_prefix('"') {
                    if let Some(end_q) = stripped.find('"') {
                        let val = stripped[..end_q].trim();
                        if val.to_ascii_lowercase().ends_with(".mp4") {
                            let p = Path::new(val);
                            let check = if p.is_absolute() {
                                p.to_path_buf()
                            } else {
                                meta_path.parent().unwrap_or_else(|| Path::new(".")).join(p)
                            };
                            return !check.exists();
                        }
                    }
                }
            }
        }
    }
    false
}

fn format_spine_label(stem: &str) -> String {
    let cleaned: String = stem
        .replace('_', " ")
        .chars()
        .map(|c| {
            let uc = c.to_ascii_uppercase();
            if uc.is_ascii_alphanumeric() || matches!(uc, ' ' | '-' | '+' | '.' | ':' | '/') {
                uc
            } else {
                ' '
            }
        })
        .collect();
    let collapsed: String = cleaned.split_whitespace().collect::<Vec<_>>().join(" ");
    let trimmed = collapsed.chars().take(14).collect::<String>();
    if trimmed.is_empty() {
        "CASSETTE".to_string()
    } else {
        trimmed
    }
}

/// UTF-8-safe middle-elided display name for the shelf preview card (preserves file extension).
pub fn format_display_name(raw: &str, max_chars: usize) -> String {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return "Untitled.wav".to_string();
    }
    let chars: Vec<char> = trimmed.chars().collect();
    if chars.len() <= max_chars {
        return trimmed.to_string();
    }
    if max_chars <= 3 {
        return chars.into_iter().take(max_chars).collect();
    }
    let tail_len = if max_chars <= 16 {
        (max_chars - 3) / 2
    } else {
        12
    };
    let head_len = max_chars.saturating_sub(3 + tail_len);
    let head: String = chars[..head_len].iter().collect();
    let tail: String = chars[chars.len() - tail_len..].iter().collect();
    format!("{}...{}", head, tail)
}

pub fn scan_export_cassettes(roots: &[PathBuf]) -> (Vec<ShelfCassette>, usize) {
    let mut all_files = Vec::new();
    for root in roots {
        collect_files_rec(root, &mut all_files);
    }

    let mut wav_keys: HashSet<(PathBuf, String)> = HashSet::new();
    let mut wav_files: Vec<PathBuf> = Vec::new();
    let mut seen_canon: HashSet<PathBuf> = HashSet::new();

    for p in &all_files {
        let Some(fname) = p.file_name().and_then(|s| s.to_str()) else {
            continue;
        };
        if is_cassette_wav_filename(fname) {
            let canon = fs::canonicalize(p).unwrap_or_else(|_| p.clone());
            if seen_canon.insert(canon) {
                if let Some(parent) = p.parent() {
                    let parent_canon = fs::canonicalize(parent).unwrap_or_else(|_| parent.to_path_buf());
                    let base_stem = wav_base_stem(fname).to_ascii_lowercase();
                    wav_keys.insert((parent_canon.clone(), base_stem));
                    wav_keys.insert((parent_canon.clone(), fname.to_ascii_lowercase()));
                    if let Some(raw_stem) = p.file_stem().and_then(|s| s.to_str()) {
                        wav_keys.insert((parent_canon, raw_stem.to_ascii_lowercase()));
                    }
                }
                wav_files.push(p.clone());
            }
        }
    }

    // Auto-clean orphaned sidecars (.thumb.png, .preview.png, .meta.json, .reely.json)
    let mut cleaned = 0usize;
    for p in &all_files {
        let Some(fname) = p.file_name().and_then(|s| s.to_str()) else {
            continue;
        };
        let Some((stem, is_json)) = strip_sidecar_suffix(fname) else {
            continue;
        };
        let parent_canon = p
            .parent()
            .map(|d| fs::canonicalize(d).unwrap_or_else(|_| d.to_path_buf()))
            .unwrap_or_default();
        let has_wav = wav_keys.contains(&(parent_canon, stem.to_ascii_lowercase()));
        let missing_mp4 = is_json && meta_references_missing_mp4(p);
        if !has_wav || missing_mp4 {
            if fs::remove_file(p).is_ok() {
                cleaned += 1;
            }
        }
    }

    let mut items = Vec::with_capacity(wav_files.len());
    for wav in wav_files {
        let name = wav
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or("cassette.wav")
            .to_string();
        let stem = wav_base_stem(&name);
        let spine_label = format_spine_label(stem);
        let meta = fs::metadata(&wav).ok();
        let size_kb = meta.as_ref().map(|m| (m.len() + 1023) / 1024).unwrap_or(0);
        let now = SystemTime::now();
        let age_days = meta.and_then(|m| m.modified().ok()).map(|mtime| {
            now.duration_since(mtime)
                .map(|d| d.as_secs() / 86_400)
                .unwrap_or(0)
        });
        let valid_wav = validate_wav_file(&wav);
        let tier = classify_wav_age_health(valid_wav, age_days);
        let variant_hash = stable_tape_hash(&name);
        let thumb_path = wav.parent().and_then(|dir| {
            [
                format!("{}.thumb.png", stem),
                format!("{}.preview.png", stem),
                format!("{}.png", stem),
                format!("{}.jpg", stem),
            ]
            .into_iter()
            .map(|cand| dir.join(cand))
            .find(|cand| cand.is_file())
        });
        items.push(ShelfCassette {
            name,
            spine_label,
            wav_path: wav,
            size_kb,
            thumb_path,
            test_mode: None,
            tier,
            age_days,
            variant_hash,
        });
    }

    items.sort_by(|a, b| a.name.to_ascii_lowercase().cmp(&b.name.to_ascii_lowercase()));
    (items, cleaned)
}

pub fn load_or_build_thumbnail(item: &ShelfCassette) -> Image {
    if let Some(ref p) = item.thumb_path {
        if let Ok(img) = Image::load_from_path(p) {
            return img;
        }
    }

    let w = 160u32;
    let h = 120u32;
    let mut buf = SharedPixelBuffer::<Rgba8Pixel>::new(w, h);
    let bytes = fs::read(&item.wav_path).ok();
    let pcm = bytes
        .as_deref()
        .map(|b| if b.len() > 44 { &b[44..b.len().min(32768 + 44)] } else { b })
        .unwrap_or(&[]);

    // Per-column peak derived from WAV payload
    let mut peaks = [0.22_f32; 160];
    if !pcm.is_empty() {
        let step = (pcm.len() / 160).max(1);
        for x in 0..160usize {
            let start = (x * step).min(pcm.len() - 1);
            let end = ((x + 1) * step).min(pcm.len());
            let mut max_dev = 0.0_f32;
            for &b in &pcm[start..end] {
                let v = ((b as i16 - 128).unsigned_abs() as f32) / 128.0;
                if v > max_dev {
                    max_dev = v;
                }
            }
            peaks[x] = max_dev.clamp(0.08, 0.92);
        }
    } else {
        for x in 0..160usize {
            peaks[x] = 0.18 + 0.35 * ((x as f32 * 0.21).sin().abs());
        }
    }

    let pixels = buf.make_mut_slice();
    for y in 0..h {
        let ny = y as f32 / h as f32;
        let scan = if y % 3 == 0 { 0.78_f32 } else { 1.0 };
        for x in 0..w {
            let nx = x as f32 / w as f32;
            // Base obsidian-to-plum vignette
            let mut r = (12.0 + 36.0 * (1.0 - ny) * (1.0 - nx)) * scan;
            let mut g = (14.0 + 18.0 * ny) * scan;
            let mut b = (26.0 + 48.0 * nx * ny) * scan;

            // Subtle CRT reticle border
            if x == 3 || x == w - 4 || y == 3 || y == h - 4 {
                r = 72.0;
                g = 175.0;
                b = 235.0;
            }

            // Center horizontal zero-axis + PCM waveform trace
            let dist_mid = (ny - 0.56).abs();
            let amp = peaks[x as usize] * 0.34;
            if dist_mid <= amp {
                let edge = dist_mid / amp.max(0.01);
                r = (70.0 + 150.0 * (1.0 - edge)) * scan;
                g = (195.0 - 80.0 * (1.0 - edge)) * scan;
                b = (242.0 - 30.0 * edge) * scan;
            }

            // Dual cassette hub rings in upper third
            for cx in [52.0_f32, 108.0_f32] {
                let dx = x as f32 - cx;
                let dy = y as f32 - 26.0;
                let d = (dx * dx + dy * dy).sqrt();
                if (d - 11.0).abs() < 1.3 {
                    r = 91.0;
                    g = 192.0;
                    b = 235.0;
                } else if (d - 4.0).abs() < 1.1 {
                    r = 212.0;
                    g = 42.0;
                    b = 73.0;
                }
            }

            let idx = (y * w + x) as usize;
            pixels[idx] = Rgba8Pixel::new(r as u8, g as u8, b as u8, 255);
        }
    }

    Image::from_rgba8(buf)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;
    use std::time::{Duration, UNIX_EPOCH};

    fn unique_tmp_path(tag: &str) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or(Duration::ZERO)
            .as_nanos();
        std::env::temp_dir().join(format!("reely_shelf_test_{}_{}.wav", tag, nanos))
    }

    fn build_pcm_wav(payload_len: u32, declared_data_len: Option<u32>, with_list: bool) -> Vec<u8> {
        let list_chunk = if with_list {
            b"LIST\x08\x00\x00\x00INFOINAM".to_vec()
        } else {
            Vec::new()
        };
        let data_hdr_len = declared_data_len.unwrap_or(payload_len);
        let riff_len = 4 + (8 + 16) + list_chunk.len() as u32 + 8 + payload_len;
        let mut out = Vec::with_capacity(riff_len as usize + 8);
        out.extend_from_slice(b"RIFF");
        out.extend_from_slice(&riff_len.to_le_bytes());
        out.extend_from_slice(b"WAVE");
        out.extend_from_slice(b"fmt ");
        out.extend_from_slice(&16u32.to_le_bytes());
        out.extend_from_slice(&1u16.to_le_bytes()); // PCM
        out.extend_from_slice(&1u16.to_le_bytes()); // Mono
        out.extend_from_slice(&44100u32.to_le_bytes());
        out.extend_from_slice(&(44100u32 * 2).to_le_bytes());
        out.extend_from_slice(&2u16.to_le_bytes()); // block_align
        out.extend_from_slice(&16u16.to_le_bytes()); // bits_per_sample
        out.extend_from_slice(&list_chunk);
        out.extend_from_slice(b"data");
        out.extend_from_slice(&data_hdr_len.to_le_bytes());
        out.resize(out.len() + payload_len as usize, 0x55);
        out
    }

    #[test]
    fn stable_hash_is_deterministic_and_distinct() {
        let a = stable_tape_hash("gladiator_nbsc.wav");
        let b = stable_tape_hash("gladiator_nbsc.wav");
        let c = stable_tape_hash("matrix_chrome.wav");
        assert_eq!(a, b);
        assert_ne!(a, c);
    }

    #[test]
    fn age_and_health_classification_boundaries() {
        assert_eq!(classify_wav_age_health(false, Some(0)), CassetteTier::CorruptGrey);
        assert_eq!(classify_wav_age_health(false, Some(40)), CassetteTier::CorruptGrey);
        assert_eq!(classify_wav_age_health(true, Some(0)), CassetteTier::FreshYellow);
        assert_eq!(classify_wav_age_health(true, Some(2)), CassetteTier::FreshYellow);
        assert_eq!(classify_wav_age_health(true, Some(3)), CassetteTier::MidBlue);
        assert_eq!(classify_wav_age_health(true, Some(30)), CassetteTier::MidBlue);
        assert_eq!(classify_wav_age_health(true, Some(31)), CassetteTier::OldRed);
        assert_eq!(classify_wav_age_health(true, None), CassetteTier::MidBlue);
    }

    #[test]
    fn wav_health_validator_handles_valid_and_corrupt_cases() {
        let p_ok = unique_tmp_path("ok");
        fs::write(&p_ok, build_pcm_wav(128, None, false)).unwrap();
        assert!(validate_wav_file(&p_ok));
        let _ = fs::remove_file(&p_ok);

        let p_list = unique_tmp_path("list");
        fs::write(&p_list, build_pcm_wav(64, None, true)).unwrap();
        assert!(validate_wav_file(&p_list));
        let _ = fs::remove_file(&p_list);

        let p_empty = unique_tmp_path("empty");
        fs::write(&p_empty, b"").unwrap();
        assert!(!validate_wav_file(&p_empty));
        let _ = fs::remove_file(&p_empty);

        let p_bad_magic = unique_tmp_path("badmagic");
        let mut f = File::create(&p_bad_magic).unwrap();
        f.write_all(&[0u8; 64]).unwrap();
        assert!(!validate_wav_file(&p_bad_magic));
        let _ = fs::remove_file(&p_bad_magic);

        let p_zero_data = unique_tmp_path("zerodata");
        fs::write(&p_zero_data, build_pcm_wav(0, Some(0), false)).unwrap();
        assert!(!validate_wav_file(&p_zero_data));
        let _ = fs::remove_file(&p_zero_data);

        let p_trunc = unique_tmp_path("trunc");
        fs::write(&p_trunc, build_pcm_wav(32, Some(4096), false)).unwrap();
        assert!(!validate_wav_file(&p_trunc));
        let _ = fs::remove_file(&p_trunc);
    }

    #[test]
    fn scan_handles_empty_missing_deleted_and_aged_exports() {
        let missing = std::env::temp_dir().join("reely_nonexistent_export_root_xyz_999");
        let (items, cleaned) = scan_export_cassettes(&[missing]);
        assert!(items.is_empty());
        assert_eq!(cleaned, 0);

        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or(Duration::ZERO)
            .as_nanos();
        let dir = std::env::temp_dir().join(format!("reely_shelf_dir_test_{}", nanos));
        fs::create_dir_all(&dir).unwrap();

        let (empty_items, empty_cleaned) = scan_export_cassettes(std::slice::from_ref(&dir));
        assert!(empty_items.is_empty());
        assert_eq!(empty_cleaned, 0);

        // Fresh valid WAV, aged valid WAV (>35d), corrupt WAV, plus an orphaned sidecar
        let fresh_wav = dir.join("fresh_clip.wav");
        fs::write(&fresh_wav, build_pcm_wav(128, None, false)).unwrap();

        let old_wav = dir.join("old_archive.wav");
        fs::write(&old_wav, build_pcm_wav(128, None, false)).unwrap();
        if let Ok(f) = File::options().write(true).open(&old_wav) {
            let forty_days_ago = SystemTime::now() - Duration::from_secs(40 * 86_400);
            let _ = f.set_modified(forty_days_ago);
        }

        let bad_wav = dir.join("broken.wav");
        fs::write(&bad_wav, b"NOT_A_WAV").unwrap();

        let orphan_thumb = dir.join("ghost_tape.thumb.png");
        fs::write(&orphan_thumb, b"png").unwrap();

        // A directory ending in .wav should be ignored cleanly
        fs::create_dir_all(dir.join("folder_named.wav")).unwrap();

        let (found, cleaned_orphans) = scan_export_cassettes(std::slice::from_ref(&dir));
        assert_eq!(found.len(), 3);
        assert_eq!(cleaned_orphans, 1);
        assert!(!orphan_thumb.exists());

        let find_tier = |name: &str| found.iter().find(|c| c.name == name).map(|c| c.tier);
        assert_eq!(find_tier("fresh_clip.wav"), Some(CassetteTier::FreshYellow));
        assert_eq!(find_tier("old_archive.wav"), Some(CassetteTier::OldRed));
        assert_eq!(find_tier("broken.wav"), Some(CassetteTier::CorruptGrey));

        // Simulate external deletion of fresh_clip.wav and verify shelf shrinks cleanly
        fs::remove_file(&fresh_wav).unwrap();
        let (after_del, _) = scan_export_cassettes(std::slice::from_ref(&dir));
        assert_eq!(after_del.len(), 2);
        assert!(after_del.iter().all(|c| c.name != "fresh_clip.wav"));

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn long_utf8_names_elide_cleanly_and_missing_thumb_falls_back() {
        assert_eq!(format_display_name("   ", 24), "Untitled.wav");
        let long_ascii = format!("{}_final_master_take.wav", "a".repeat(140));
        let elided = format_display_name(&long_ascii, 42);
        assert_eq!(elided.chars().count(), 42);
        assert!(elided.contains("..."));
        assert!(elided.ends_with(".wav"));

        let long_utf8 = format!("{}_cassette_ümlaut_漢字.wav", "é".repeat(80));
        let elided_utf8 = format_display_name(&long_utf8, 36);
        assert_eq!(elided_utf8.chars().count(), 36);
        assert!(elided_utf8.ends_with(".wav"));

        let spine = format_spine_label("___very_long_ascii_tape_label_name_12345___");
        assert!(spine.chars().count() <= 14);
        assert_eq!(format_spine_label("!!!"), "CASSETTE");

        // Missing file thumbnail fallback must not panic
        let ghost = ShelfCassette {
            name: "missing.wav".to_string(),
            spine_label: "MISSING".to_string(),
            wav_path: PathBuf::from("/tmp/definitely_missing_reely_cassette_987654.wav"),
            size_kb: 0,
            thumb_path: Some(PathBuf::from("/tmp/missing_thumb_987654.png")),
            test_mode: None,
            tier: CassetteTier::CorruptGrey,
            age_days: None,
            variant_hash: stable_tape_hash("missing.wav"),
        };
        let _img = load_or_build_thumbnail(&ghost);
    }

    #[test]
    fn scans_vault_tagged_nbsc_plus_wav_exports() {
        let nanos = SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let dir = std::env::temp_dir().join(format!(
            "reely_shelf_vault_tagged_{}_{}",
            std::process::id(),
            nanos
        ));
        fs::create_dir_all(&dir).unwrap();
        let vault_name =
            "Bad Apple_160x120_vfr17.4fps_movie.wav.NBSC_plus.t4.vfr17.4fps.auto.stereo.vbi";
        let vault_wav = dir.join(vault_name);
        fs::write(&vault_wav, build_pcm_wav(256, None, false)).unwrap();

        let valid_sidecar = dir.join("Bad Apple_160x120_vfr17.4fps_movie.thumb.png");
        fs::write(&valid_sidecar, b"png_stub").unwrap();

        assert!(is_cassette_wav_filename(vault_name));
        assert!(!is_cassette_wav_filename("Bad Apple_160x120_vfr17.4fps_movie.thumb.png"));
        assert!(!is_cassette_wav_filename("clip.wav.meta.json"));
        assert!(!is_cassette_wav_filename("clip.wav.txt"));
        assert_eq!(
            wav_base_stem(vault_name),
            "Bad Apple_160x120_vfr17.4fps_movie"
        );

        let (found, cleaned) = scan_export_cassettes(std::slice::from_ref(&dir));
        assert_eq!(found.len(), 1);
        assert_eq!(cleaned, 0);
        assert!(valid_sidecar.exists());
        assert_eq!(found[0].name, vault_name);
        assert_eq!(found[0].spine_label, "BAD APPLE 160X");
        assert_eq!(found[0].tier, CassetteTier::FreshYellow);

        let _ = fs::remove_dir_all(&dir);
    }
}
