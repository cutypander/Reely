// Built-in Documentation, Interactive Reference, FAQ & Live Deck Inspector data/search module.
// Keeps structured manual content, plain-English deck synthesis, and keyword search decoupled from main.rs.

use std::collections::HashSet;
use std::time::{Duration, Instant};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ChapterSpec {
    pub id: &'static str,
    pub num_code: &'static str,
    pub title: &'static str,
    pub subtitle: &'static str,
    pub badge: &'static str,
    pub workspace_id: &'static str,
    pub workspace_label: &'static str,
    pub is_live: bool,
    pub keywords: &'static str,
}

#[derive(Clone, Copy, Debug)]
pub struct DocCardSpec {
    pub id: &'static str,
    pub chapter_id: &'static str,
    pub tag: &'static str,
    pub heading: &'static str,
    pub lead: &'static str,
    pub bullets: [&'static str; 5],
    pub callout_kind: &'static str, // "" | "tip" | "warning" | "tech"
    pub callout_title: &'static str,
    pub callout_body: &'static str,
    pub keywords: &'static str,
}

#[derive(Clone, Copy, Debug)]
pub struct FaqSpec {
    pub id: &'static str,
    pub chapter_id: &'static str,
    pub category_tag: &'static str,
    pub question: &'static str,
    pub answer: &'static str,
    pub callout_kind: &'static str, // "" | "tip" | "warning" | "tech"
    pub callout_text: &'static str,
    pub keywords: &'static str,
}

/// Snapshot of a registered deck profile passed from Calibration state into the Info inspector.
#[derive(Clone, Debug)]
pub struct LiveDeckInput {
    pub name: String,
    pub is_active: bool,
    pub is_playback_target: bool,
    pub calibrated: bool,
    pub bypassed: bool,
    pub bias_idx: i32,
    pub bias_label: String,
    pub bias_spec: String,
    pub ceiling_hz: f32,
    pub age_days: i32,
    pub expiry_days: i32,
    pub capstan: String,
    pub wow: String,
    pub noise: String,
    pub snr: String,
    pub tbc: String,
    pub tx_gain: String,
    pub squelch: String,
    pub hpf: String,
    pub wpctl: String,
}

/// Synthesized two-tier human + engineering projection for a registered deck card.
#[derive(Clone, Debug, PartialEq)]
pub struct ProjectedDeckInfo {
    pub name: String,
    pub is_active: bool,
    pub is_playback_target: bool,
    pub calibrated: bool,
    pub bypassed: bool,
    pub expired: bool,
    pub status_badge: String,
    pub health_tier: &'static str, // "good" | "warn" | "muted" | "blue"
    pub health_headline: String,
    pub plain_narrative: String,
    pub bias_summary: String,
    pub ceiling_summary: String,
    pub age_expiry_summary: String,
    pub expanded: bool,
    pub deep_telemetry_open: bool,
    pub tel_capstan: String,
    pub tel_wow: String,
    pub tel_noise: String,
    pub tel_snr: String,
    pub tel_tbc: String,
    pub tel_tx_gain: String,
    pub tel_squelch: String,
    pub tel_hpf: String,
    pub tel_wpctl: String,
}

#[derive(Clone, Debug)]
pub struct ChapterNavProjection {
    pub spec: ChapterSpec,
    pub match_count: usize,
    pub has_matches: bool,
}

#[derive(Clone, Debug)]
pub struct InfoFilterResult {
    pub active_chapter: ChapterSpec,
    pub search_active: bool,
    pub total_matches: usize,
    pub search_summary: String,
    pub show_deck_section: bool,
    pub chapters: Vec<ChapterNavProjection>,
    pub cards: Vec<DocCardSpec>,
    pub decks: Vec<ProjectedDeckInfo>,
    pub faqs: Vec<(FaqSpec, bool)>,
}

/// Coalesces live keystroke updates in the Info search box so `[INFO]` logs one settled query.
pub struct SearchLogDebouncer {
    last_logged: String,
    pending: Option<(Instant, String)>,
    debounce: Duration,
}

impl SearchLogDebouncer {
    pub fn new(debounce: Duration) -> Self {
        Self {
            last_logged: String::new(),
            pending: None,
            debounce,
        }
    }

    pub fn record(&mut self, query: &str, now: Instant) {
        let trimmed = query.trim().to_string();
        if trimmed == self.last_logged {
            self.pending = None;
        } else {
            self.pending = Some((now, trimmed));
        }
    }

    pub fn flush_now(&mut self, query: &str) -> Option<String> {
        let trimmed = query.trim().to_string();
        self.pending = None;
        if trimmed != self.last_logged {
            self.last_logged = trimmed.clone();
            if !trimmed.is_empty() {
                return Some(trimmed);
            }
        }
        None
    }

    pub fn clear(&mut self) {
        self.pending = None;
        self.last_logged.clear();
    }

    pub fn has_pending(&self) -> bool {
        self.pending.is_some()
    }

    pub fn poll_ready(&mut self, now: Instant) -> Option<String> {
        let (ts, q) = self.pending.as_ref()?;
        if now.duration_since(*ts) >= self.debounce {
            let settled = q.clone();
            self.pending = None;
            if settled != self.last_logged {
                self.last_logged = settled.clone();
                if !settled.is_empty() {
                    return Some(settled);
                }
            }
        }
        None
    }
}

pub const CHAPTERS: &[ChapterSpec] = &[
    ChapterSpec {
        id: "quickstart",
        num_code: "01",
        title: "Quickstart & Overview",
        subtitle: "Digital -> Analog Cassette / Optical -> Digital pipeline, input headroom & UI fallback stack",
        badge: "START HERE",
        workspace_id: "dashboard",
        workspace_label: "Open Dashboard",
        is_live: false,
        keywords: "quickstart overview analog digital dbfs vu clipping headroom fallback tkinter cli pipeline",
    },
    ChapterSpec {
        id: "deck_info",
        num_code: "02",
        title: "Info on Your Deck",
        subtitle: "Live plain-English inspector & deep engineering telemetry for your registered cassette decks",
        badge: "LIVE REGISTRY",
        workspace_id: "calibration",
        workspace_label: "Open Calibration",
        is_live: true,
        keywords: "deck profile pioneer sony nakamichi tascam capstan wow flutter snr noise squelch tbc wpctl bias ceiling",
    },
    ChapterSpec {
        id: "video_studio",
        num_code: "03",
        title: "Video Studio & NBSC+",
        subtitle: "ENC / DEC / LIVE 3D CRT monitor, Movie Mode V1 & V2, VBI audio & Export shelf color codes",
        badge: "VIDEO · NBSC+",
        workspace_id: "video_studio",
        workspace_label: "Open Video Studio",
        is_live: false,
        keywords: "video studio nbsc+ encode decode live crt 3d movie mode v1 v2 vbi shelf yellow blue red grey cassette",
    },
    ChapterSpec {
        id: "data_archival",
        num_code: "04",
        title: "Data & Archival",
        subtitle: "5-mode FSK text, bulk file container, 10-stage video crusher, WAV restorer & playable exporter",
        badge: "FSK · ARCHIVE",
        workspace_id: "data_archival",
        workspace_label: "Open Data & Archival",
        is_live: false,
        keywords: "data archival fsk text bulk files 10-stage crush decode wav playable export block size crc",
    },
    ChapterSpec {
        id: "music_studio",
        num_code: "05",
        title: "Music Studio (SID/MIDI)",
        subtitle: "2-stage modern audio -> polyphonic MIDI -> Commodore 64 6581/8580 SID synthesizer pipeline",
        badge: "C64 · SID / MIDI",
        workspace_id: "media_music",
        workspace_label: "Open Music Studio",
        is_live: false,
        keywords: "music studio sid midi c64 6581 8580 3-voice 6-voice dual remapping prg translated chiptune",
    },
    ChapterSpec {
        id: "retro_sandbox",
        num_code: "06",
        title: "Retro Sandbox",
        subtitle: "Zero-auto-exec Mystery Sandbox header parser & inline Cartoon Retro TV legacy emulator",
        badge: "SAFE SANDBOX",
        workspace_id: "retro_sandbox",
        workspace_label: "Open Retro Sandbox",
        is_live: false,
        keywords: "retro sandbox mystery header confirm auto-boot legacy games prg tap d64 dsk atr tzx c64 atari zx apple tv",
    },
    ChapterSpec {
        id: "tape_transport",
        num_code: "07",
        title: "Tape Transport & Audio",
        subtitle: "3-station wireframe I/O console, Feedback Loop Guard, Auto-Encode Watch (DCD) & Red Book CD-DA",
        badge: "ROUTING · DCD",
        workspace_id: "tape_transport",
        workspace_label: "Open Tape Transport",
        is_live: false,
        keywords: "tape transport monitor record play feedback loop guard dcd auto-encode decode sound filter optical cd-da",
    },
    ChapterSpec {
        id: "calibration",
        num_code: "08",
        title: "Calibration & Tape Bias",
        subtitle: "Bias-first 4-part hardware sweep, 16s return analysis & frequency response color legend",
        badge: "SWEEP · EQ",
        workspace_id: "calibration",
        workspace_label: "Open Calibration",
        is_live: false,
        keywords: "calibration tape bias type i ferric type ii chrome type iv metal 4-part sweep pre-emphasis de-emphasis green red amber cyan",
    },
    ChapterSpec {
        id: "packets_faq",
        num_code: "09",
        title: "Packets, System & FAQ",
        subtitle: "Core vs Feature Packs, self-test & session logs, Developer Mode & troubleshooting FAQ",
        badge: "PACKETS · FAQ",
        workspace_id: "packets",
        workspace_label: "Open Installed Packets",
        is_live: false,
        keywords: "packets core feature modified spool system self-test logs developer mode sim f9 faq clipping dcd roll-off export",
    },
    ChapterSpec {
        id: "history",
        num_code: "10",
        title: "History & Origins",
        subtitle: "The story of Reely, NBSC+ ('NTSC By Sound' Cassette), ancestor formats & the hardware devices behind them",
        badge: "HISTORY · LINEAGE",
        workspace_id: "dashboard",
        workspace_label: "Return to Dashboard",
        is_live: false,
        keywords: "history origin reely nbsc+ ntsc by sound sharp r10 pixelvision pxl-2000 kansas city standard kcs sstv mac compact cassette philips datasette red book",
    },
];

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ResolvedTopic {
    pub chapter: ChapterSpec,
    pub effective_query: String,
    pub is_telemetry_deep_link: bool,
    pub used_fallback: bool,
    pub fallback_notice: String,
}

fn sanitize_search_tokens(raw_query: &str) -> (String, Vec<String>) {
    let clean: String = raw_query
        .chars()
        .map(|c| if c.is_control() { ' ' } else { c })
        .collect();
    let trimmed = clean.split_whitespace().collect::<Vec<_>>().join(" ");
    let tokens: Vec<String> = trimmed
        .split_whitespace()
        .map(|t| t.to_ascii_lowercase())
        .filter(|t| !t.is_empty())
        .take(12)
        .collect();
    (trimmed, tokens)
}

fn truncate_display(s: &str, max_chars: usize) -> String {
    let count = s.chars().count();
    if count <= max_chars || max_chars < 4 {
        return s.to_string();
    }
    let mut out: String = s.chars().take(max_chars - 1).collect();
    out.push('…');
    out
}

pub fn find_chapter_exact(id: &str) -> Option<ChapterSpec> {
    let norm = id.trim().to_ascii_lowercase();
    if norm.is_empty() {
        return None;
    }
    CHAPTERS.iter().copied().find(|c| c.id == norm)
}

pub fn find_chapter(id: &str) -> ChapterSpec {
    find_chapter_exact(id).unwrap_or(CHAPTERS[0])
}

pub fn resolve_open_topic(
    chapter_id: &str,
    raw_query: &str,
    live_decks: &[LiveDeckInput],
) -> ResolvedTopic {
    let exact_ch = find_chapter_exact(chapter_id);
    let chapter = exact_ch.unwrap_or(CHAPTERS[0]);
    let chapter_fallback = exact_ch.is_none();

    let (clean_q, tokens) = sanitize_search_tokens(raw_query);
    if chapter.id == "deck_info" && clean_q.eq_ignore_ascii_case("telemetry") {
        return ResolvedTopic {
            chapter,
            effective_query: String::new(),
            is_telemetry_deep_link: true,
            used_fallback: false,
            fallback_notice: String::new(),
        };
    }

    if !tokens.is_empty() {
        let empty = HashSet::new();
        let probe = filter_info_view(chapter.id, &clean_q, live_decks, &empty, &empty, &empty);
        if probe.total_matches > 0 {
            let notice = if chapter_fallback {
                format!(
                    "Unknown topic '{}' — filtered '{}'",
                    truncate_display(chapter_id.trim(), 24),
                    truncate_display(&clean_q, 28)
                )
            } else {
                String::new()
            };
            return ResolvedTopic {
                chapter,
                effective_query: clean_q,
                is_telemetry_deep_link: false,
                used_fallback: chapter_fallback,
                fallback_notice: notice,
            };
        }
        return ResolvedTopic {
            chapter,
            effective_query: String::new(),
            is_telemetry_deep_link: false,
            used_fallback: true,
            fallback_notice: format!(
                "Topic '{}' not found — showing {}",
                truncate_display(&clean_q, 28),
                chapter.title
            ),
        };
    }

    let fallback_notice = if chapter_fallback {
        let label = chapter_id.trim();
        if label.is_empty() {
            "Opened Quickstart & Overview".to_string()
        } else {
            format!(
                "Unknown topic '{}' — showing {}",
                truncate_display(label, 28),
                chapter.title
            )
        }
    } else {
        String::new()
    };

    ResolvedTopic {
        chapter,
        effective_query: String::new(),
        is_telemetry_deep_link: false,
        used_fallback: chapter_fallback,
        fallback_notice,
    }
}

pub fn matching_faq_ids(raw_query: &str) -> Vec<&'static str> {
    let (_trimmed, tokens) = sanitize_search_tokens(raw_query);
    if tokens.is_empty() {
        return Vec::new();
    }
    FAQ_ITEMS
        .iter()
        .filter(|f| faq_matches_tokens(f, &tokens))
        .map(|f| f.id)
        .collect()
}

pub const DOC_CARDS: &[DocCardSpec] = &[
    // -----------------------------------------------------------------------
    // 01. Quickstart & Overview
    // -----------------------------------------------------------------------
    DocCardSpec {
        id: "qs_pipeline",
        chapter_id: "quickstart",
        tag: "ARCHITECTURE",
        heading: "What Reely Does: Digital -> Analog Tape / Optical -> Digital",
        lead: "Reely turns ordinary analog audio cassettes and Red Book optical CDs into resilient offline carriers for video (NBSC+), arbitrary files, UTF-8 text, Commodore 64 SID music, and 8-bit software.",
        bullets: [
            "1. Calibrate Once: Measure your physical cassette deck's real speed, noise floor, and -3 dB high-frequency ceiling.",
            "2. Modulate / Encode: Pack video frames, files, or chiptunes into bandwidth-governed WAV audio tailored to your tape formulation.",
            "3. Record to Physical Media: Play the modulated stream out of your PC Line-Out into your cassette deck or burn DAO to CD-R/CD-RW.",
            "4. Capture & Demodulate: Play the tape or disc back into PC Line-In; Reely locks sync, compensates deck EQ/drift, and verifies CRC.",
            "5. Formats Covered: Cassette NBSC+ video, FSK text/bulk archives, Red Book CD-DA audio, C64 SID/MIDI music, and .prg/.tap/.d64/.atr/.tzx/.dsk retro software.",
        ],
        callout_kind: "tip",
        callout_title: "TIP · USE LINE-IN & LINE-OUT, NOT HEADSET MIC PORTS",
        callout_body: "Connect your deck's REC / LINE IN to your PC Line-Out, and your deck's PLAY / LINE OUT to a stereo Line-In interface. Combination laptop mic jacks often apply mono summing and aggressive voice AGC that corrupts modem carriers.",
        keywords: "pipeline modulate demodulate line-in line-out agc cassette cd-r crc workflow supported formats",
    },
    DocCardSpec {
        id: "qs_headroom",
        chapter_id: "quickstart",
        tag: "ESSENTIAL AUDIO RULE",
        heading: "Analog 0 dB VU Is NOT Digital 0.0 dBFS — Leave Headroom!",
        lead: "On an analog cassette deck, pushing needles to 0 dB VU (or +2 dB on Type II/IV) warms the signal with gradual magnetic saturation. On your PC's ADC input, 0.0 dBFS is a brick wall.",
        bullets: [
            "Target -6 dBFS to -3 dBFS peaks on your PC capture meter when recording return audio from your cassette deck.",
            "Hitting digital 0.0 dBFS chops waveform peaks flat (hard digital clipping), which chokes bass and makes music sound cut off.",
            "Clipped square-wave harmonics flood the upper passband, smearing NBSC+ luma detail and causing FSK bit errors.",
            "Loud clipped transients can masquerade as carrier pilots and false-trigger Auto-Encode Watch (DCD) during ordinary music.",
            "",
        ],
        callout_kind: "warning",
        callout_title: "WARNING · AVOID 0.0 DBFS DIGITAL CLIPPING",
        callout_body: "Always set your cassette deck's analog VU meters normally on tape, then lower your PC / audio-interface input gain until loudest peaks sit comfortably between -6 dBFS and -3 dBFS.",
        keywords: "0 db vu 0.0 dbfs -6 dbfs -3 dbfs clipping bass distorted cut off headroom adc dcd",
    },
    DocCardSpec {
        id: "qs_fallback",
        chapter_id: "quickstart",
        tag: "RESILIENCE",
        heading: "Three-Tier UI Fallback Stack (Slint -> Tkinter -> CLI)",
        lead: "Reely is engineered for long-term archival reliability so you can always encode or recover data from a tape even on stripped-down or headless machines.",
        bullets: [
            "Tier 1 — Slint Primary UI: Hardware-accelerated Obsidian/Crimson studio shell with live 3D CRT monitor, vector response curves, and real-time routing meters.",
            "Tier 2 — Tkinter Lightweight Fallback: Minimal desktop fallback UI automatically available if GPU/windowing drivers are unavailable.",
            "Tier 3 — CLI Last Resort ('--cli'): Always-locked core terminal interface for SSH recovery, batch scripting, and emergency tape decoding.",
            "Configure your preferred fallback chain anytime under Settings -> Audio, Tape & Hardware Defaults.",
            "",
        ],
        callout_kind: "tech",
        callout_title: "TECH NOTE · CORE CLI PACKET IS NEVER UNINSTALLABLE",
        callout_body: "Even if optional feature packs are uninstalled in Installed Packets, the GUI and CLI Core Packs remain protected so emergency recovery is always reachable.",
        keywords: "fallback stack slint tkinter cli headless recovery --cli core pack",
    },

    // -----------------------------------------------------------------------
    // 02. Info on Your Deck (Introductory Overview above Live Deck Cards)
    // -----------------------------------------------------------------------
    DocCardSpec {
        id: "dk_overview",
        chapter_id: "deck_info",
        tag: "DECK PROFILE ARCHITECTURE",
        heading: "What Reely Stores & Tracks for Every Cassette Deck",
        lead: "No two physical cassette transports age identically. Reely stores a dedicated per-deck hardware fingerprint so Video Studio and Data & Archival automatically fit signals inside your deck's true physical passband.",
        bullets: [
            "What Is Stored: Motor speed & drift (Capstan %), pitch stability (Wow & Flutter), quiet-tape Noise Floor & SNR, Bias chemistry (Type I / II / IV), measured -3 dB frequency ceiling, and calibration age.",
            "Single-Deck vs. Two-Deck Split: Keep a unified profile when one deck both records and plays back, or pair separate Record -> Playback profiles when archiving on a studio deck and playing back on a portable Walkman.",
            "Expiry Windows & Bypass Flags: Set a 1–365 day calibration reminder window (default 30d) as heads/pinch-rollers accumulate oxide, or toggle Bypass Calibration for raw uncompensated pass-through.",
            "Inspect Your Live Registry Below: Click any deck card below to read its plain-English behavior summary, or open 'Deep Telemetry / Big-Brain Specs' for raw engineering figures.",
            "",
        ],
        callout_kind: "tip",
        callout_title: "TIP · HEADER 'CAL' PILL TOGGLES RAW BYPASS INSTANTLY",
        callout_body: "Clicking the green 'CAL: ACTIVE (<Deck>)' pill in the top bar toggles raw calibration bypass across the suite without deleting your stored deck curves.",
        keywords: "what reely stores deck profile single-deck two-deck split expiry bypass capstan ceiling noise age",
    },

    // -----------------------------------------------------------------------
    // 03. Video Studio & NBSC+
    // -----------------------------------------------------------------------
    DocCardSpec {
        id: "vs_modes",
        chapter_id: "video_studio",
        tag: "ENC · DEC · LIVE",
        heading: "Video Studio Modes & Movie Mode V1 vs. V2",
        lead: "NBSC+ (\"NTSC By Sound\" Cassette Plus) packs progressive 4:3 or vertical frames plus synchronized audio into analog cassette or Red Book CD-DA bandwidth.",
        bullets: [
            "ENC (Encode): Select Tape (NBSC+) or Optical CD-DA, pick a resolution/FPS preset or custom WxH, choose Video-First (VBI Digital Audio) or Music-First (Channel Split L/R), and check live slot/bandwidth physics.",
            "Movie Mode V1 (Lookahead + ROI): Temporal scene lookahead and region-of-interest bit allocation that prioritizes motion faces/foregrounds on tight Type I/II tape budgets.",
            "Movie Mode V2 (Stereo Parallel / Auto-Director): Unlocks dual-channel L+R parallel scanlines, Auto-Director adaptive frame/detail swaps, and silent Ch2 hi-res detail boosting.",
            "DEC (Decode): Demodulates recorded NBSC+ WAV captures or performs a Full Disc Swipe on optical CDs back into standard .mp4 video or playable .wav masters.",
            "LIVE (3D CRT Monitor): Real-time receiver stage with coupled shoebox deck, right-side SYNC / TRIM / GAIN / BIAS rotary dials, and live DCD carrier lock.",
        ],
        callout_kind: "tip",
        callout_title: "TIP · RESPECT THE PHYSICS WARNING PILL",
        callout_body: "When requested WxH x FPS exceeds your tape tier's clean kHz ceiling, click the animated Physics Warning Pill and choose 'Use Safe Preset' to avoid smeared horizontal detail.",
        keywords: "nbsc+ enc dec live movie mode v1 v2 vbi music-first auto-director physics warning pill",
    },
    DocCardSpec {
        id: "vs_crt_shelf",
        chapter_id: "video_studio",
        tag: "3D CRT & SHELF COLORS",
        heading: "Reading the 3D CRT Receiver & 2-Tier Export Cassette Shelf",
        lead: "In LIVE mode, orbit or use the circular navigation nodes to inspect the right-hand tuning dials, left-hand shoebox transport, or rotate 180° behind the CRT to browse the 2-tier Export cassette rack.",
        bullets: [
            "Yellow Cassettes (Fresh): Newly exported .wav masters modified within the last 3 days, validated with intact RIFF/WAVE PCM headers.",
            "Blue Cassettes (Moderate Age): Healthy archived .wav masters between 3 and 30 days old.",
            "Red Cassettes (Aged Archive): Older .wav exports (>30 days old) — still playable, flagged so long-term archives stand out.",
            "Grey Cassettes (Corrupt / Invalid): Empty, truncated, or malformed .wav header detected during non-blocking Export folder scan.",
            "Bottom Calibration Tapes (Cyan Accent): Permanent built-in CAL-RES, CAL-BARS, and CAL-MOTION procedural test feeds for verifying CRT geometry without user files.",
        ],
        callout_kind: "tech",
        callout_title: "TECH NOTE · DETERMINISTIC PER-TAPE SPINE VARIATION",
        callout_body: "Each user cassette hashes its filename (FNV-1a) to keep a consistent label accent across sessions while strictly preserving Yellow / Blue / Red / Grey health color coding.",
        keywords: "3d crt monitor export shelf color coding yellow blue red grey corrupt cal-res cal-bars cal-motion shoebox dials",
    },
    DocCardSpec {
        id: "vs_clean_loop",
        chapter_id: "video_studio",
        tag: "THROUGHPUT GUIDE",
        heading: "Getting Clean Digital -> Cassette -> Digital NBSC+ Video",
        lead: "Analog tape rewards clean head contact and matched bandwidth. Follow these four checks whenever NBSC+ frames show horizontal tearing or soft color:",
        bullets: [
            "Clean Heads & Disable Dolby NR: Turn OFF Dolby B/C/S and DBX on your physical deck — companders alter high-frequency phase and distort NBSC+ sync edges.",
            "Match Tape Tier to Physical Cassette: Use Type II Chrome (~14.5 kHz) or Type IV Metal (~17–18 kHz) for higher frame rates; keep Type I Ferric (~11.6 kHz) at conservative presets.",
            "Skip the Clear Plastic Leader: Roll 5–8 seconds into magnetic oxide before hitting Encode/Play so the initial sync header isn't lost.",
            "Fine-Tune Sync & Right-Side CRT Dials: Adjust H-Sync / Back Porch timing (or use Auto Pilot Lock / Manual H-Sync Override in DEC) alongside SYNC BUFFER and VIDEO TRIM on the CRT flank to stabilize worn transports.",
            "",
        ],
        callout_kind: "warning",
        callout_title: "WARNING · TURN OFF DOLBY B / C / S ON HARDWARE DECKS",
        callout_body: "Hardware noise-reduction circuits dynamically pump high frequencies, skewing NBSC+ pixel luma levels and FSK mark/space tones. Always record and play Reely carriers with Dolby NR OFF.",
        keywords: "dolby nr off clean heads leader tape throughput sync tearing trim h-sync back porch sync lock",
    },

    // -----------------------------------------------------------------------
    // 04. Data & Archival
    // -----------------------------------------------------------------------
    DocCardSpec {
        id: "da_five_modes",
        chapter_id: "data_archival",
        tag: "5 UNIFIED MODES",
        heading: "Data & Archival Modes: TEXT, BULK, VID, DEC & EXP",
        lead: "Data & Archival consolidates every non-realtime file, text, and high-compression archival tool into five left-rail stations:",
        bullets: [
            "TEXT (Text & Data): Two-way FSK UTF-8 block-packer for field notes, Markdown docs, and source code with tunable block byte sizes (default 256 B) and direct text-console decode.",
            "BULK (Bulk Files): Multi-file and image archive packer that bundles arbitrary formats with per-block CRC32 checksums and directory metadata.",
            "VID (Video Archival): 10-Stage perceptual media crusher and static image format converter designed to squeeze long clips or photo sets onto a single C-60/C-90 side.",
            "DEC (Decode WAV): Universal restorer that inspects modulated tape WAV recordings and reconstructs original documents, bulk archives, or crushed media.",
            "EXP (Export File): Converts internal vault containers (e.g. .wav.NBSC_plus.<tag>) into standard standalone playable .wav files for external players or CD burners.",
        ],
        callout_kind: "tip",
        callout_title: "TIP · SMALLER BLOCK SIZES SURVIVE TAPE DROPOUTS BETTER",
        callout_body: "On older or well-worn Type I Ferric tapes, drop FSK Block Size from 512 B down to 128 B or 256 B so a single oxide dropout only affects a tiny recoverable frame.",
        keywords: "text bulk vid dec exp fsk utf-8 block size 256 10-stage crush playable wav vault",
    },

    // -----------------------------------------------------------------------
    // 05. Music Studio (SID/MIDI)
    // -----------------------------------------------------------------------
    DocCardSpec {
        id: "ms_two_stage",
        chapter_id: "music_studio",
        tag: "2-STAGE TRANSLATOR",
        heading: "Block 1 (Audio -> MIDI) & Block 2 (C64 6581/8580 SID Synthesis)",
        lead: "Music Studio translates modern recordings (.wav, .mp3, .flac, .ogg, .opus, .m4a) or existing .mid scores into authentic Commodore 64 SID chiptune arrangements ready for hardware or tape.",
        bullets: [
            "Stage 1 — Polyphonic MIDI Transcription: Analyzes harmonic partials, bass lines, and transient envelopes to extract a clean multi-track .mid file into Translated/.",
            "Stage 2 — C64 SID Synthesis & Packing: Maps voices onto 1 MHz MOS 6581 (warm nonlinear analog filter) or MOS 8580 (clean precision filter) registers with VBI/NMI 50/60 Hz timing and 4-bit volume saturation.",
            "3-Voice (Safe): Classic single-SID 3-oscillator allocation using smart melody/bass priority and fast arpeggio packing for 100% stock C64 compatibility.",
            "6-Voice (Dual) & Remapping: Dual-SID stereo ($D400 + $D420) 6-voice polyphony for rich arrangements, or custom instrument-to-pulse/saw/triangle Remapping.",
            "Multi-Format Outputs: Export intermediate .mid, runnable C64 .prg, .sid chiptune files, or modulated cassette .wav audio.",
        ],
        callout_kind: "tech",
        callout_title: "TECH NOTE · 6581 VS. 8580 FILTER CHARACTER",
        callout_body: "Choose MOS 6581 for gritty 1983 warmth and filter distortion, or MOS 8580 for cleaner multi-mode resonant sweeps when translating dense modern electronic tracks.",
        keywords: "music studio stage 1 stage 2 block 1 block 2 midi sid 6581 8580 3-voice 6-voice remapping prg translated",
    },

    // -----------------------------------------------------------------------
    // 06. Retro Sandbox
    // -----------------------------------------------------------------------
    DocCardSpec {
        id: "rs_mystery",
        chapter_id: "retro_sandbox",
        tag: "ZERO AUTO-EXEC",
        heading: "Mystery Sandbox: Safe Header Parsing & Manual Confirmation",
        lead: "Unknown cassette WAVs or vintage disk images can contain anything from plain FSK text notes to NBSC+ video or executable 6502/Z80 machine code. Mystery Sandbox inspects before acting.",
        bullets: [
            "Auto-Boot & Auto-Execution Strictly Disabled: Loading a file in '1. Load & Inspect Header' reads only framing magic, directory blocks, and CRC checksums in memory.",
            "Payload-Gated Confirmation Strip: Only actions valid for the verified payload unlock (Parse Text, Play SID, Extract Files, Boot Game, Decode NBSC, or Play Retro Tape).",
            "Audit Report: Review exact container signature, integrity check, and recommended action in the monospace Header Inspection Report before clicking Confirm.",
            "Settings Guard: 'Require Manual Confirm in Retro Sandbox' is enabled by default under Settings -> Feature Modules & Workspace.",
            "",
        ],
        callout_kind: "warning",
        callout_title: "WARNING · NEVER BYPASS INSPECTION ON UNKNOWN TAPES",
        callout_body: "Feeding misidentified binary tape audio straight into an audio speaker or wrong decoder wastes time and ears — let Mystery Sandbox classify the header in <50 ms first.",
        keywords: "mystery sandbox safe header parser auto-boot disabled manual confirm crc",
    },
    DocCardSpec {
        id: "rs_legacy",
        chapter_id: "retro_sandbox",
        tag: "LEGACY / GAMES",
        heading: "Supported 8-Bit Formats & Inline Cartoon Retro TV Display",
        lead: "The Legacy / Games tab pairs deep hardware recognition with an inline 4:3 Cartoon Retro TV emulator viewport and Datasette/FSK tape exporter:",
        bullets: [
            "Commodore 64 (.prg, .tap, .d64): MOS 6510 @ 0.985 MHz, VIC-II PAL/NTSC raster, MOS 6581 SID, Track 18 BAM directory & BASIC SYS stub inspection.",
            "Atari 800XL / 130XE (.atr): MOS 6502C 'SALLY' @ 1.79 MHz, ANTIC + GTIA display lists, 4-channel POKEY audio & 600-baud SIO sector framing.",
            "Sinclair ZX Spectrum 48K (.tzx): Zilog Z80A @ 3.50 MHz, ULA 256x192 attribute VRAM, 1-bit Beeper & TZX pilot/pulse block timing.",
            "Apple II / IIe (.dsk): WDC 65C02 @ 1.023 MHz, DOS 3.3 Track 17 VTOC catalog, Hi-Res HGR pages & KC-1200 cassette conversion.",
            "Interactive VHF Test Dial: While the Retro TV is RUNNING, click the side VHF dial to cycle CH 1 Live Raster, CH 2 Color Bars, CH 3 Calibration Grid, and CH 4 RF Static.",
        ],
        callout_kind: "tip",
        callout_title: "TIP · ROUND-TRIP TO CASSETTE & SANDBOX",
        callout_body: "Use 'Encode -> Cassette WAV' to modulate any .prg/.d64/.atr/.tzx into a real tape-ready waveform, then click 'Inspect Tape in Sandbox' to verify its header framing.",
        keywords: "legacy games prg tap d64 atr tzx dsk c64 atari zx spectrum apple ii cartoon retro tv vhf",
    },

    // -----------------------------------------------------------------------
    // 07. Tape Transport & Audio
    // -----------------------------------------------------------------------
    DocCardSpec {
        id: "tt_console",
        chapter_id: "tape_transport",
        tag: "3-STATION CONSOLE",
        heading: "Wireframe Routing Console & Built-In Feedback Loop Guard",
        lead: "Tape Transport visualizes your full-duplex audio plumbing across three pure-vector stations with live embedded signal meters and circular '< / >' device switchers:",
        bullets: [
            "Left Station — Monitor (Isolated Card): Selects which speakers/headphones let you listen in. Visually isolated from deck I/O so monitoring never gets confused with recording.",
            "Center Station — Record from Deck (Mic on Stand): Selects the hardware capture input receiving audio from your cassette deck's Line-Out.",
            "Right Station — Play to Deck (Headphones on Stand): Selects the hardware output feeding modulated carriers into your cassette deck's Line-In.",
            "Built-In Feedback Loop Guard: Automatically displays 'BLOCKED: Feedback Loop!' and disarms live pass-through whenever Monitor and Play-to-Deck point to the same output sink.",
            "",
        ],
        callout_kind: "warning",
        callout_title: "WARNING · WHY FEEDBACK LOOP GUARD BLOCKS MATCHING ROUTES",
        callout_body: "If live monitor audio routes out to the exact same jack feeding your cassette deck's input (with tape source monitoring on), an instant full-scale howl can damage ears and tweeters. Point Monitor to separate headphones.",
        keywords: "tape transport 3-station monitor record play feedback loop guard blocked wireframe meters",
    },
    DocCardSpec {
        id: "tt_dcd_optical",
        chapter_id: "tape_transport",
        tag: "DCD · FILTER · CD-DA",
        heading: "Auto-Encode Watch (DCD), Decode Sound Filter & Optical CD-DA",
        lead: "Below the routing stage, Tape Transport manages unattended carrier capture, ear-friendly modem muting, and Red Book optical disc operations:",
        bullets: [
            "Auto-Encode Watch (DCD): Listens on Record-from-Deck for a valid Reely FSK/NBSC+ pilot tone above squelch, automatically capturing incoming tape blocks into Loop_folder/ and stopping cleanly at carrier drop.",
            "Decode Sound Filter: Attenuates piercing 2.4–14 kHz FSK/NBSC+ modem screech on your Monitor headphones while keeping full-bandwidth raw samples flowing untouched to the decoder.",
            "6s Cable / Loopback Test: Sends a calibrated reference burst out Play-to-Deck and verifies return peak dBFS and SNR on Record-from-Deck before you commit a 45-minute tape side.",
            "Optical Disc (CD-DA): Burns lossless 44.1 kHz 16-bit Red Book tracks (DAO) or rips opticalNBSC+ / archival audio tracks without lossy compression.",
            "Universal Top-Bar Eject: Immediately halts active streaming/daemons with a 1.5s hardware debounce and ejects optical/virtual transport media safely.",
        ],
        callout_kind: "tip",
        callout_title: "TIP · ENABLE DECODE SOUND FILTER FOR LATE-NIGHT SESSIONS",
        callout_body: "Decode Sound Filter only filters your human Monitor ear feed — it never alters the raw ADC capture buffer used for CRC-verified decoding.",
        keywords: "auto-encode watch dcd decode sound filter loopback optical disc cd-da red book eject",
    },

    // -----------------------------------------------------------------------
    // 08. Calibration & Tape Bias
    // -----------------------------------------------------------------------
    DocCardSpec {
        id: "cal_workflow",
        chapter_id: "calibration",
        tag: "4-PART SWEEP",
        heading: "Why Tape Bias Comes First & Running the 2-Step Sweep",
        lead: "Cassette formulations have dramatically different magnetic coercivity and treble equalization. Always pick your Tape Bias Type at the top of Calibration before pressing Step 1:",
        bullets: [
            "Type I (Ferric / Normal · 120 µs EQ): Warm midrange, ~10.5–12.0 kHz ceiling, higher hiss floor — ideal for FSK text, SID music, and standard NBSC+ presets.",
            "Type II (Chrome / CrO2 · 70 µs EQ): Lower noise floor (+4–5 dB SNR) and ~13.5–15.5 kHz ceiling — the sweet spot for Movie Mode NBSC+ and dense bulk archives.",
            "Type IV (Metal · 70 µs EQ): Highest saturation headroom and ~16.5–18.0 kHz studio ceiling — handles high-FPS Movie Mode V2 stereo feeds cleanly.",
            "Step 1 — Play 4-Part Sweep (~13.5s): Press Record on your physical deck, then click Step 1 to lay down the sync pilot, 1 kHz capstan speed tone, 100 Hz–18 kHz log sweep, and silence noise window.",
            "Step 2 — Record 16s Return & Analyze: Rewind the tape to the start of the sweep, press Play on your deck, and click Step 2 so Reely computes your real response curve and saves it to the active profile.",
        ],
        callout_kind: "tip",
        callout_title: "TIP · SET PHYSICAL DECK BIAS SWITCH TO MATCH",
        callout_body: "If your deck has a manual Tape Selector switch (Normal / CrO2 / Metal) instead of automatic shell-notch sensing, match it to the Bias Type selected in Reely.",
        keywords: "calibration tape bias type i ferric type ii chrome type iv metal 120us 70us 4-part sweep 13.5s 16s",
    },
    DocCardSpec {
        id: "cal_legend",
        chapter_id: "calibration",
        tag: "SPECTRUM LEGEND",
        heading: "Reading the High-Resolution Frequency Response Colors",
        lead: "The 100 Hz – 18 kHz logarithmic graph plots four color-coded curves so you can diagnose deck health and emphasis compensation at a glance:",
        bullets: [
            "Green Curve (#2ECC71 — Healthy Passband): Measured frequencies sitting above your -3 dB cutoff ceiling where carriers transfer cleanly without bit smearing.",
            "Red Curve (#EF4444 — High-Freq Roll-Off): Frequencies past the -3 dB drop-off where head gap losses, azimuth skew, or oxide limits attenuate treble rapidly.",
            "Amber Curve (#F59E0B — Pre-Emphasis Rec): Gentle treble boost Reely applies before recording to lift weak upper-band carriers above tape hiss without saturating the head.",
            "Cyan Curve (#5BC0EB — De-Emphasis Play): Complementary playback EQ & phase shelf applied on return capture to flatten the passband back to 0 dB.",
            "",
        ],
        callout_kind: "tech",
        callout_title: "TECH NOTE · TWO-DECK SPLIT COMPENSATION",
        callout_body: "In Two-Deck Split mode, Pre-Emphasis (Amber) targets your Recording deck's head ceiling while De-Emphasis (Cyan) compensates your Played-Back-On deck's playback curve.",
        keywords: "frequency response color legend green red amber cyan pre-emphasis de-emphasis -3 db roll-off",
    },

    // -----------------------------------------------------------------------
    // 09. Packets, System & FAQ
    // -----------------------------------------------------------------------
    DocCardSpec {
        id: "pk_rules",
        chapter_id: "packets_faq",
        tag: "PACKET MANAGER",
        heading: "Installed Packets: Core Packs vs. Feature Packs & Modified Badges",
        lead: "Installed Packets manages modular subsystems with animated cassette SpoolSwitches (wound tape = ON, empty hub = OFF) and strict safety guards:",
        bullets: [
            "GUI (CORE PACK · Locked): Always active and non-uninstallable; supports 'Reinstall / Verify' integrity checks.",
            "CLI (CORE PACK · Disable-Only): Can be toggled via its SpoolSwitch or verified, never uninstalled — guarantees '--cli' emergency access.",
            "Feature Packs (NBSC_Plus, Data_Archival, Music, Retro_Box): Support full toggle, Update, Reinstall / Verify, Uninstall, and 1-click Install.",
            "Amber 'Modified' Badges & Filter Pills: Tracks every session change ('Updated · Restart', 'Disabled', 'Installed', 'Uninstalled', 'Verified') and filters by All, Installed, Uninstalled, or Modified.",
            "",
        ],
        callout_kind: "tip",
        callout_title: "TIP · RESTART BANNER AFTER UPDATING ACTIVE PACKETS",
        callout_body: "When an installed packet pulls a new revision or toggles runtime hooks, an amber Modified badge marks the card so you know a quick UI restart will load the fresh module cleanly.",
        keywords: "installed packets core pack feature pack spoolswitch modified uninstall install nbsc_plus retro_box",
    },
    DocCardSpec {
        id: "sys_devmode",
        chapter_id: "packets_faq",
        tag: "SYSTEM & DEV MODE",
        heading: "Self-Test, Centralized Session Logs & Developer Mode",
        lead: "System and Settings give you full transparency into hardware health, reproducible session trails, and simulation tools:",
        bullets: [
            "5-Stage Self-Test & Loopback: Verifies Audio I/O, FSK Modem framing, NBSC+ Pipeline, File Permissions, and Packet Integrity with PASS / WARN / FAIL badges.",
            "Centralized Ring-Buffer Session Logs: Captures up to 750 zero-spam timestamped events tagged by subsystem ([UI], [NAV], [TOPBAR], [VIDEO], [DATA], [MUSIC], [TRANSPORT], [CAL], [PACKETS], [SYSTEM], [RETRO], [SETTINGS], [INFO]).",
            "Copy & Export Diagnostics: Filter by ALL / INFO / WARN / ERROR and copy or export logs to attach clear repro trails to bug reports.",
            "Settings -> Developer Mode (Default OFF): Tucks testing-only widgets out of everyday view. Turning it ON reveals the top-bar 'Sim F9' harness & 'DEV' badge, Calibration 'Offline Sweep WAV & Virtual Deck Emulation', and Video Studio 'Lab / Tape Simulation'.",
            "",
        ],
        callout_kind: "tech",
        callout_title: "TECH NOTE · NOTHING IS HIDDEN IN REELY",
        callout_body: "Developer Mode never locks features behind secret flags — it simply keeps simulation harnesses out of your daily recording workspace until you flip the switch in Settings.",
        keywords: "system self-test loopback session logs ring buffer developer mode sim f9 virtual deck tape sim bug report",
    },

    // -----------------------------------------------------------------------
    // 10. History & Origins
    // -----------------------------------------------------------------------
    DocCardSpec {
        id: "hist_reely",
        chapter_id: "history",
        tag: "REELY TIMELINE",
        heading: "From Python Modem Experiments to the Obsidian Analog Suite",
        lead: "Reely began as an open-source cassette tape data modem and analog-video research toolkit (`Reely_Core`), asking how much modern digital media could survive a trip through ordinary magnetic audio tape.",
        bullets: [
            "Origins in CLI & Tkinter Modems: Early builds paired a Kansas City Standard (KCS) AFSK file/text modem with raw waveform tools (`launch.py` / `main.py`), focusing on surviving tape hiss, dropouts, and wow/flutter.",
            "Expanding Into Video, Music & Calibration: Added the NBSC / NBSC+ video codec, a 2-stage Audio -> MIDI -> C64 SID chiptune translator, a zero-auto-exec Retro Sandbox header inspector, and automated 4-part deck sweeps.",
            "Modular Packet Architecture: Split subsystems into protected Core Packs (`GUI`, `CLI`) alongside toggleable Feature Packs (`NBSC_Plus`, `Data_Archival`, `Music`, `Retro_Box`) and Red Book CD-DA disc mastering.",
            "Slint Studio Evolution: Evolved from dense GTK4 windows into the Rust/Slint suite — uniting dark smoked-glass workspaces, an interactive 3D CRT receiver deck, and a permanent 3-tier recovery chain (Slint -> Tkinter -> CLI).",
            "",
        ],
        callout_kind: "tech",
        callout_title: "TECH NOTE · DESIGNED FOR REAL ANALOG SURVIVAL",
        callout_body: "Every subsystem in Reely traces back to physical tape limits encountered in real deck tests — from `<35 Hz` AC-coupling droop to capstan drift and magnetic head treble roll-off.",
        keywords: "reely history timeline python reely_core gtk4 tkinter cli slint modular packet",
    },
    DocCardSpec {
        id: "hist_nbsc_plus",
        chapter_id: "history",
        tag: "NBSC+ EVOLUTION",
        heading: "How NBSC+ (\"NTSC By Sound\" Cassette) Evolved",
        lead: "NBSC stands for \"NTSC By Sound\" Cassette — a custom analog-hybrid video format engineered specifically to squeeze color motion video and live audio through a real cassette deck's 30 Hz – 12,000 Hz audio passband.",
        bullets: [
            "NBSC v1 (Legacy FM + QAM): Early proof-of-concept encoding modulated luminance and chroma with narrowband FM and QAM carriers, proving recognizable frames could ride standard cassette audio at 1-7/8 ips.",
            "NBSC v2 / NBSC+ (`N2` Hybrid Codec): Rebuilt around physical Sharp R10 cassette behavior — pairing a 1500 Hz capstan-speed pilot, 300-baud Hamming(7,4) + CRC-16 FSK headers (`N2` magic), and 600-baud mid-tape VITC recovery packets.",
            "Beating Tape Physics: Tiled polarity-alternating BT.601 Y and line-alternating Cb/Cr MAC scanlines (<=160 px chunks) defeated `<35 Hz` AC-coupling baseline droop, backed by sub-sample TBC and Dropout Concealment (DOC).",
            "VBI Audio & Movie Mode V1/V2: Embedded VBI digital audio inside blanking intervals, followed by Movie Mode V1 (lookahead + ROI) and V2 ('Sketchy Packing') with 3-frame lookahead audio conditioning, stereo L+R lanes, and 44.1 kHz Red Book CD-DA support.",
            "",
        ],
        callout_kind: "tip",
        callout_title: "ORIGIN · NAMED AFTER SHARP R10 PASSBAND BENCHMARKS",
        callout_body: "Presets like `r10_standard` and `r10_movie_v2` directly honor the Sharp R10 portable cassette deck whose 30 Hz – 12 kHz passband anchored NBSC+ protocol constants.",
        keywords: "nbsc nbsc+ ntsc by sound cassette v1 v2 n2 sharp r10 vitc tbc doc mac bt.601 movie mode sketchy packing",
    },
    DocCardSpec {
        id: "hist_format_origins",
        chapter_id: "history",
        tag: "FORMAT ORIGINS",
        heading: "Broadcast, Amateur Radio & Microcomputer Ancestors",
        lead: "NBSC+ and Reely's archival codecs stand on four decades of classic analog television, amateur radio, and optical disc standards:",
        bullets: [
            "1953 NTSC & Analog MAC Television: Borrowed horizontal sync pulses, front/back calibration porches, and time-multiplexed Y / Cb / Cr components (MAC) because separating luma and chroma avoids the severe hue distortion caused by tape wow/flutter on NTSC 3.58 MHz subcarriers.",
            "1958–1970s Slow-Scan TV (SSTV) & NBTV: Amateur radio operators proved still and slow-scan pictures could travel inside ordinary 3 kHz voice channels using audio-frequency luminance tones; Reely scales that principle up for 12–18 kHz cassette hi-fi.",
            "1975 Kansas City Standard (KCS / Byte Standard): Drafted by hobbyists in Kansas City, Missouri to store programs on ordinary voice cassette decks using 1200 Hz and 2400 Hz AFSK tones — the direct ancestor of Reely's Data & Archival modem and `N2` leader headers.",
            "1980 Philips/Sony Red Book CD-DA: Uncompressed 44.1 kHz 16-bit linear optical PCM gives NBSC+ a zero-flutter, wideband optical sibling alongside analog magnetic tape.",
            "",
        ],
        callout_kind: "tech",
        callout_title: "TECH NOTE · WHY MAC BEATS COMPOSITE CHROMA ON TAPE",
        callout_body: "Standard VHS shifts chroma down to 629 kHz to fit wide helical drums, while audio tape moves far too slowly for a phase-locked 3.58 MHz subcarrier. Time-compressed component MAC lets wow/flutter get corrected directly by TBC.",
        keywords: "ntsc mac multiplexed analogue components sstv nbtv kansas city standard 1975 afsk 1200 2400 red book cd-da 1980",
    },
    DocCardSpec {
        id: "hist_origin_devices",
        chapter_id: "history",
        tag: "ORIGINATING HARDWARE",
        heading: "The Physical Devices Behind These Formats",
        lead: "Every preset, 3D model, and hardware quirk inside Reely connects back to real physical devices designed for magnetic tape, optical discs, and CRT phosphors:",
        bullets: [
            "Philips Compact Cassette (1963) & Shoebox/Studio Decks: Standardized 3.81 mm tape running at 1-7/8 ips (4.76 cm/s) — spanning shoebox recorders (Sharp R10, Sony TCM-37V) and studio 3-head decks (Pioneer CT-770, Sony TC-K611S, Nakamichi BX-300, Tascam 122 MkIII) across Type I/II/IV coatings.",
            "Fisher-Price PXL-2000 \"Pixelvision\" (1987): The cult toy camcorder that recorded moving black-and-white video and audio onto ordinary CrO2 Type II audio cassettes by pulling the tape past fixed heads at ~9x normal audio speed (~16.875 ips).",
            "8-Bit Tape-Era Microcomputers: Commodore 64 + 1530 Datasette + MOS 6581/8580 SID, Atari 800XL + 410 Program Recorder, Sinclair ZX Spectrum 48K, and Apple II DOS 3.3 Disk II — all represented in Music Studio and Retro Sandbox.",
            "4:3 Shadow-Mask CRT Displays & Optical Disc Writers: Curved 4:3 cathode-ray tubes inspire Reely's vector CRT receivers, while DAO Red Book CD-R/CD-RW drives extend Reely's carriers from magnetic oxide to optical polycarbonate pits.",
            "",
        ],
        callout_kind: "tip",
        callout_title: "TIP · SEE THE DEVICES LIVE IN VIDEO STUDIO & RETRO SANDBOX",
        callout_body: "Switch to Video Studio -> LIVE to inspect the coupled shoebox deck and 4:3 CRT monitor on a 20x20 mm bench grid, or boot Retro Sandbox -> Legacy / Games for the rabbit-ear retro TV.",
        keywords: "compact cassette 1963 philips sharp r10 pioneer nakamichi tascam sony fisher-price pxl-2000 pixelvision 1987 commodore datasette 6581 sid crt",
    },
];

pub const FAQ_ITEMS: &[FaqSpec] = &[
    FaqSpec {
        id: "faq_clipping_bass",
        chapter_id: "packets_faq",
        category_tag: "AUDIO · CLIPPING",
        question: "Why does music or bass sound cut off, choked, or distorted on the monitor?",
        answer: "Your cassette deck's Line-Out is hitting digital 0.0 dBFS on your PC's audio input. Unlike analog tape (where 0 dB VU / +2 dB gently saturates), digital ADCs hard-clip everything above 0.0 dBFS into flat-topped square waves, which crushes low-end bass excursions and distorts transients. Lower your PC / USB interface Line-In gain until loudest peaks sit between -6 dBFS and -3 dBFS.",
        callout_kind: "warning",
        callout_text: "Aim for -6 dBFS to -3 dBFS input peaks on PC — never treat digital 0.0 dBFS like an analog 0 dB VU needle.",
        keywords: "music bass cut off choked distorted monitor 0.0 dbfs -6 dbfs -3 dbfs clipping gain",
    },
    FaqSpec {
        id: "faq_dcd_false_trigger",
        chapter_id: "packets_faq",
        category_tag: "TRANSPORT · DCD",
        question: "Why did Auto-Encode Watch (DCD) false-trigger during normal music playback?",
        answer: "Two things commonly trip Data Carrier Detect during non-modem audio: (1) hot or clipped music generating dense high-frequency harmonics across the FSK/NBSC+ pilot band, or (2) a DCD squelch threshold set too close to your deck's analog floor. Drop your PC input gain so music peaks stay around -6 dBFS to -3 dBFS, or disarm Auto-Encode Watch in Tape Transport while listening to regular music tapes.",
        callout_kind: "tip",
        callout_text: "Check your deck's 'DCD Squelch' metric under Info on Your Deck -> Deep Telemetry (typically -36 to -40 dBFS).",
        keywords: "dcd auto-encode watch trigger false music playback squelch harmonics clipping",
    },
    FaqSpec {
        id: "faq_refurb_rolloff",
        chapter_id: "packets_faq",
        category_tag: "CALIBRATION · HEADS",
        question: "Why does a freshly refurbished deck still roll off early at 9–11 kHz?",
        answer: "New belts and pinch rollers fix speed & wow/flutter, but high-frequency ceiling depends on magnetic head wear (gap widening), head azimuth angle relative to the tape path, residual oxide glaze, internal bias trap aging, or accidentally leaving Dolby B/C switched ON. That is why Reely's 4-part Calibration measures your real physical -3 dB response curve instead of trusting 1990s brochure specs.",
        callout_kind: "tech",
        callout_text: "Clean the head with 99% isopropyl alcohol, confirm Dolby NR is OFF, match Tape Bias Type, and re-run the 13.5s sweep.",
        keywords: "freshly refurbished deck roll off early azimuth head wear dolby calibration response",
    },
    FaqSpec {
        id: "faq_saved_paths",
        chapter_id: "packets_faq",
        category_tag: "STORAGE · PATHS",
        question: "Where are my exported WAVs, SID translations, captures, and logs saved?",
        answer: "Reely organizes outputs into three clean working folders: 'Export/' holds encoded NBSC+ WAV masters, Red Book disc exports, system diagnostic logs, and exported Settings JSON; 'Translated/' holds 2-stage extracted .mid files and C64 .sid / .prg / .wav chiptune renders; and 'Loop_folder/' holds automatic DCD carrier captures and 16-second return calibration sweeps.",
        callout_kind: "tip",
        callout_text: "You can inspect or verify your active Export/Config directory anytime in Settings -> Storage, Paths & Maintenance.",
        keywords: "where saved exported files logs export/ translated/ loop_folder/ json paths",
    },
    FaqSpec {
        id: "faq_line_vs_mic",
        chapter_id: "quickstart",
        category_tag: "QUICKSTART · I/O",
        question: "Can I use my laptop's built-in 3.5mm combo headset jack with a cassette deck?",
        answer: "For playback out to a deck (PC -> Deck Line-In), a stereo headphone/line jack works fine at ~70–80% volume. For recording back into the PC (Deck Line-Out -> PC), built-in headset mic inputs are usually mono and apply aggressive voice noise-suppression that destroys FSK and NBSC+ tones. Use a dedicated stereo Line-In port or an inexpensive USB stereo line-in audio interface.",
        callout_kind: "tip",
        callout_text: "Run Tape Transport -> 6s Cable / Loopback Test to verify clean stereo SNR before recording.",
        keywords: "laptop 3.5mm headset mic jack usb stereo line-in interface loopback",
    },
    FaqSpec {
        id: "faq_two_deck_split",
        chapter_id: "deck_info",
        category_tag: "DECK PROFILES",
        question: "When should I use Two-Deck Split mode instead of Single Deck?",
        answer: "Use Single Deck (Rec & Play) whenever the same physical cassette deck records and plays back your tape. Switch Calibration to Two-Deck Split (Rec -> Play) when you record master tapes on a high-end 3-head home deck (e.g. Nakamichi or Pioneer) but play them back on a different portable Walkman or secondary deck with an earlier treble roll-off.",
        callout_kind: "tech",
        callout_text: "Two-Deck Split pre-emphasizes for Deck A's record head while shaping playback de-emphasis for Deck B.",
        keywords: "two-deck split single deck walkman record playback profile",
    },
    FaqSpec {
        id: "faq_nbsc_shelf_grey",
        chapter_id: "video_studio",
        category_tag: "NBSC+ · SHELF",
        question: "Why is one of my cassettes colored Grey on the 3D CRT rear shelf?",
        answer: "During Export folder scanning, Reely performs a fast non-blocking RIFF/WAVE header and chunk validation check. If a .wav file is 0 bytes, still mid-write from an external tool, or has a corrupted fmt/data chunk, it appears Grey so you don't waste tape trying to stream a broken file.",
        callout_kind: "tip",
        callout_text: "Yellow (<3d), Blue (3–30d), and Red (>30d) indicate healthy validated WAVs grouped by file modification age.",
        keywords: "grey cassette rear shelf corrupt wav header yellow blue red",
    },
    FaqSpec {
        id: "faq_fsk_block_size",
        chapter_id: "data_archival",
        category_tag: "FSK · RELIABILITY",
        question: "What FSK Block Size (Bytes) works best for worn Type I cassettes?",
        answer: "256 Bytes is the balanced default for clean Type I and Type II tapes. If a vintage cassette has physical creases or audible dropouts, lower Block Size to 128 Bytes so framing resynchronizes twice as often. On pristine Type II/IV tape or Optical CD-DA, 512 Bytes reduces framing overhead for faster throughput.",
        callout_kind: "tip",
        callout_text: "Always leave 4–5 seconds of blank magnetic tape after the plastic leader before starting an FSK archive.",
        keywords: "fsk block size bytes 128 256 512 dropouts worn type i",
    },
    FaqSpec {
        id: "faq_sid_voices",
        chapter_id: "music_studio",
        category_tag: "SID · POLYPHONY",
        question: "Should I pick 3-Voice (Safe) or 6-Voice (Dual) in Music Studio?",
        answer: "Pick 3-Voice (Safe) if you want authentic single-chip MOS 6581/8580 output that runs on a stock Commodore 64 (.prg / .sid). Pick 6-Voice (Dual) when translating lush modern multi-instrument songs where bass, chords, and lead vocals overlap simultaneously and you plan to listen via stereo dual-SID emulation or cassette WAV.",
        callout_kind: "tech",
        callout_text: "3-Voice (Safe) uses fast VBI arpeggio packing to simulate chords across 3 hardware oscillators.",
        keywords: "3-voice safe 6-voice dual sid polyphony c64 oscillators arpeggio",
    },
    FaqSpec {
        id: "faq_sandbox_confirm",
        chapter_id: "retro_sandbox",
        category_tag: "SANDBOX · SECURITY",
        question: "Why are all confirmation buttons disabled until I click '1. Load & Inspect Header'?",
        answer: "By design, Retro Sandbox refuses to guess payload types from file extensions alone. Clicking '1. Load & Inspect Header' parses the container signature in memory first and unlocks only the matching handlers (e.g. unlocking 'Boot Game' for verified C64/Atari binaries while keeping NBSC+ video or SID handlers locked).",
        callout_kind: "tip",
        callout_text: "Auto-boot remains permanently disabled even if you relax manual confirmation prompts in Settings.",
        keywords: "confirm buttons disabled load inspect header mystery sandbox auto-boot",
    },
    FaqSpec {
        id: "faq_feedback_blocked",
        chapter_id: "tape_transport",
        category_tag: "ROUTING · GUARD",
        question: "Why does Tape Transport say 'BLOCKED: Feedback Loop!' when I turn on Monitor?",
        answer: "Your Monitor station (left) and Play-to-Deck station (right) are currently routed to the exact same audio output device. Allowing live input pass-through into the same jack feeding your deck creates an immediate acoustic/electrical feedback howl. Use the '< / >' arrows on Monitor to select a separate headphone output.",
        callout_kind: "warning",
        callout_text: "Separating Monitor headphones from your Line-Out deck feed clears the guard immediately.",
        keywords: "blocked feedback loop monitor play to deck routing howl",
    },
    FaqSpec {
        id: "faq_bias_mismatch",
        chapter_id: "calibration",
        category_tag: "BIAS · EQ",
        question: "What happens if I calibrate a Type II Chrome tape with Type I Ferric selected?",
        answer: "Type I uses 120 µs playback equalization while Type II and Type IV use 70 µs (which provides ~4.5 dB more hiss reduction in the treble). Selecting the wrong bias chemistry skews Reely's Pre-Emphasis/De-Emphasis reference shelf and misreports expected headroom. Always select the matching Bias Type before pressing Step 1.",
        callout_kind: "warning",
        callout_text: "Check the cassette shell top notches: Type II has wider bias cutouts next to the write-protect tabs; Type IV adds center metal notches.",
        keywords: "wrong bias type ii chrome type i ferric 120us 70us shell notches",
    },
    FaqSpec {
        id: "faq_hist_r10",
        chapter_id: "history",
        category_tag: "HISTORY · NBSC+",
        question: "What does NBSC+ actually stand for, and why are presets named 'r10_standard'?",
        answer: "NBSC stands for \"NTSC By Sound\" Cassette (`NBSC+` denotes the enhanced v2 hybrid codec with TBC, DOC, Hamming FEC, and VBI digital audio). Early NBSC v2 codecs were calibrated strictly around the 30 Hz – 12,000 Hz passband of the Sharp R10 cassette deck, which gave presets such as `r10_standard`, `r10_rt_15fps`, and `r10_movie_v2` their names.",
        callout_kind: "tech",
        callout_text: "Reely uses an `N2` magic signature in FSK leader and VITC mid-tape headers so decoded captures stay recognizable years later.",
        keywords: "nbsc ntsc by sound r10_standard sharp r10 n2 codec name",
    },
    FaqSpec {
        id: "faq_hist_pxl2000",
        chapter_id: "history",
        category_tag: "HISTORY · HARDWARE",
        question: "How does NBSC+ compare to the 1987 Fisher-Price PXL-2000 (Pixelvision) or VHS?",
        answer: "VHS uses spinning diagonal helical-scan heads to capture ~3 MHz of wide video bandwidth on 1/2-inch tape, while the Fisher-Price PXL-2000 modified fixed audio heads and pulled compact cassettes at ~16.875 ips (~9x normal speed) for grayscale 120x90 images. NBSC+ instead operates at standard 1-7/8 ips (4.76 cm/s) linear speed through completely unmodified consumer cassette decks using audio-band component MAC, TBC, and FSK error correction.",
        callout_kind: "tip",
        callout_text: "Because NBSC+ stays inside ordinary line-level audio bandwidth (30 Hz – 18 kHz), it works on cassettes, PCM recorders, and Red Book CDs alike.",
        keywords: "pixelvision pxl-2000 fisher-price vhs helical scan 1-7/8 ips speed difference",
    },
];

/// Builds a two-tier plain-English + deep-telemetry card from a live registered `CalDeckProfile`.
pub fn synthesize_deck_info(
    d: &LiveDeckInput,
    expanded: bool,
    deep_telemetry_open: bool,
) -> ProjectedDeckInfo {
    let expired = d.calibrated && d.age_days > d.expiry_days;
    let khz = d.ceiling_hz / 1000.0;

    let mut role_parts: Vec<&str> = Vec::new();
    if d.is_active {
        role_parts.push("ACTIVE");
    }
    if d.is_playback_target {
        role_parts.push("PLAY TARGET");
    }

    let cal_part = if d.bypassed && d.is_active {
        "BYPASSED"
    } else if !d.calibrated {
        "UNCALIBRATED"
    } else if expired {
        "EXPIRED"
    } else {
        "CALIBRATED"
    };
    role_parts.push(cal_part);
    let status_badge = role_parts.join(" · ");

    let (health_tier, health_headline, plain_narrative) = if d.bypassed && d.is_active {
        (
            "warn",
            format!(
                "Calibration currently bypassed — raw uncompensated pass-through active ({:.1} kHz stored curve on standby).",
                khz
            ),
            "Reely is holding this deck's measured EQ and gain curve in memory without applying pre/de-emphasis. Click 'CAL: BYPASSED' in the top bar or toggle Bypass off in Calibration to re-engage compensation.".to_string(),
        )
    } else if !d.calibrated || d.ceiling_hz <= 0.0 {
        (
            "muted",
            format!(
                "Uncalibrated profile — using safe nominal {} defaults until measured.",
                d.bias_label
            ),
            "Reely has not recorded a return sweep from this transport yet, so bandwidth limits fall back to conservative defaults. Run Steps 1 & 2 in Calibration (~30 seconds total) to measure its true ceiling and wow/flutter.".to_string(),
        )
    } else if khz >= 16.2 {
        (
            "blue",
            format!(
                "Extended studio passband up to {:.1} kHz — superb for Type IV Metal, Movie Mode V2 & high-rate FSK.",
                khz
            ),
            format!(
                "With {} dynamic range and flat response out to {:.1} kHz, this transport handles stereo parallel NBSC+ video, 512-byte FSK archival blocks, and dual-SID chiptunes with generous treble headroom.",
                d.snr, khz
            ),
        )
    } else if khz >= 13.0 {
        (
            "good",
            format!(
                "Healthy wide passband up to {:.1} kHz — great for {}, 160x120 NBSC+ video & bulk archives.",
                khz, d.bias_label
            ),
            format!(
                "Measured {} SNR with clean treble tracking to {:.1} kHz and {} pitch stability. Ideal everyday workhorse for Movie Mode V1/V2 video, 256-byte FSK data, and C64 SID tape masters.",
                d.snr, khz, d.wow
            ),
        )
    } else if khz >= 10.0 {
        (
            "good",
            format!(
                "Healthy standard passband up to {:.1} kHz — great for Type I Ferric, SID audio & standard NBSC+.",
                khz
            ),
            format!(
                "Rolls off gently above {:.1} kHz ({} SNR). Works reliably for standard NBSC+ presets, 256-byte FSK text/file blocks, and retro C64/ZX cassette waveforms; avoid pushing 15+ FPS hi-res video without Movie Mode V1.",
                khz, d.snr
            ),
        )
    } else {
        (
            "warn",
            format!(
                "Early high-frequency roll-off at {:.1} kHz — best kept to conservative FSK & low-rate NBSC+ presets.",
                khz
            ),
            format!(
                "Treble drops -3 dB by {:.1} kHz ({} wow/flutter). Clean the tape head, confirm Dolby NR is switched OFF, and use 128-byte FSK blocks or compact NBSC+ resolutions for dependable recovery.",
                khz, d.wow
            ),
        )
    };

    let health_tier = if expired && health_tier == "good" {
        "warn"
    } else {
        health_tier
    };

    let eq_us = if d.bias_idx == 0 { "120 µs EQ" } else { "70 µs EQ" };
    let bias_summary = format!("{} · {}", d.bias_label, eq_us);

    let ceiling_summary = if d.calibrated && d.ceiling_hz > 0.0 {
        format!("{:.1} kHz (-3 dB ceiling)", khz)
    } else {
        let _ = &d.bias_spec;
        "Not measured (nominal)".to_string()
    };

    let age_expiry_summary = if !d.calibrated {
        format!("Needs 4-part sweep · {}d expiry window", d.expiry_days)
    } else if expired {
        format!(
            "{}d old · EXPIRED ({}d window — re-sweep recommended)",
            d.age_days, d.expiry_days
        )
    } else if d.age_days == 0 {
        format!("Just calibrated · Valid ({}d left)", d.expiry_days)
    } else {
        let left = (d.expiry_days - d.age_days).max(0);
        format!("{}d old · Valid ({}d left of {}d)", d.age_days, left, d.expiry_days)
    };

    ProjectedDeckInfo {
        name: d.name.clone(),
        is_active: d.is_active,
        is_playback_target: d.is_playback_target,
        calibrated: d.calibrated,
        bypassed: d.bypassed,
        expired,
        status_badge,
        health_tier,
        health_headline,
        plain_narrative,
        bias_summary,
        ceiling_summary,
        age_expiry_summary,
        expanded,
        deep_telemetry_open,
        tel_capstan: d.capstan.clone(),
        tel_wow: d.wow.clone(),
        tel_noise: d.noise.clone(),
        tel_snr: d.snr.clone(),
        tel_tbc: d.tbc.clone(),
        tel_tx_gain: d.tx_gain.clone(),
        tel_squelch: d.squelch.clone(),
        tel_hpf: d.hpf.clone(),
        tel_wpctl: d.wpctl.clone(),
    }
}

fn contains_ci(haystack: &str, needle_lower: &str) -> bool {
    haystack.to_ascii_lowercase().contains(needle_lower)
}

fn card_matches_tokens(card: &DocCardSpec, tokens: &[String]) -> bool {
    let chapter = find_chapter(card.chapter_id);
    tokens.iter().all(|tok| {
        contains_ci(card.heading, tok)
            || contains_ci(card.lead, tok)
            || contains_ci(card.tag, tok)
            || contains_ci(card.callout_title, tok)
            || contains_ci(card.callout_body, tok)
            || contains_ci(card.keywords, tok)
            || contains_ci(chapter.title, tok)
            || contains_ci(chapter.keywords, tok)
            || card.bullets.iter().any(|b| !b.is_empty() && contains_ci(b, tok))
    })
}

fn faq_matches_tokens(faq: &FaqSpec, tokens: &[String]) -> bool {
    let chapter = find_chapter(faq.chapter_id);
    tokens.iter().all(|tok| {
        contains_ci(faq.question, tok)
            || contains_ci(faq.answer, tok)
            || contains_ci(faq.category_tag, tok)
            || contains_ci(faq.callout_text, tok)
            || contains_ci(faq.keywords, tok)
            || contains_ci(chapter.title, tok)
            || contains_ci(chapter.keywords, tok)
    })
}

fn deck_matches_tokens(deck: &ProjectedDeckInfo, tokens: &[String]) -> bool {
    tokens.iter().all(|tok| {
        contains_ci(&deck.name, tok)
            || contains_ci(&deck.status_badge, tok)
            || contains_ci(&deck.health_headline, tok)
            || contains_ci(&deck.plain_narrative, tok)
            || contains_ci(&deck.bias_summary, tok)
            || contains_ci(&deck.ceiling_summary, tok)
            || contains_ci(&deck.tel_capstan, tok)
            || contains_ci(&deck.tel_wow, tok)
            || contains_ci(&deck.tel_snr, tok)
            || contains_ci(&deck.tel_squelch, tok)
            || contains_ci(&deck.tel_wpctl, tok)
            || "deck profile capstan wow flutter snr squelch tbc wpctl".contains(tok.as_str())
    })
}

/// Computes the complete chapter navigation state, visible documentation cards, live deck cards,
/// and FAQ accordions for the current `active_chapter_id` and `raw_query`.
pub fn filter_info_view(
    active_chapter_id: &str,
    raw_query: &str,
    live_decks: &[LiveDeckInput],
    open_decks: &HashSet<String>,
    open_telemetry: &HashSet<String>,
    open_faqs: &HashSet<String>,
) -> InfoFilterResult {
    let active_chapter = find_chapter(active_chapter_id);
    let (trimmed, tokens) = sanitize_search_tokens(raw_query);
    let search_active = !tokens.is_empty();

    let all_projected_decks: Vec<ProjectedDeckInfo> = live_decks
        .iter()
        .map(|d| {
            let expanded = open_decks.contains(&d.name);
            let deep_open = open_telemetry.contains(&d.name);
            synthesize_deck_info(d, expanded, deep_open)
        })
        .collect();

    if !search_active {
        let chapters: Vec<ChapterNavProjection> = CHAPTERS
            .iter()
            .copied()
            .map(|spec| ChapterNavProjection {
                spec,
                match_count: 0,
                has_matches: true,
            })
            .collect();

        let cards: Vec<DocCardSpec> = DOC_CARDS
            .iter()
            .copied()
            .filter(|c| c.chapter_id == active_chapter.id)
            .collect();

        let show_deck_section = active_chapter.id == "deck_info";
        let decks = if show_deck_section {
            all_projected_decks
        } else {
            Vec::new()
        };

        let faqs: Vec<(FaqSpec, bool)> = FAQ_ITEMS
            .iter()
            .copied()
            .filter(|f| f.chapter_id == active_chapter.id)
            .map(|f| (f, open_faqs.contains(f.id)))
            .collect();

        return InfoFilterResult {
            active_chapter,
            search_active: false,
            total_matches: 0,
            search_summary: String::new(),
            show_deck_section,
            chapters,
            cards,
            decks,
            faqs,
        };
    }

    // Search mode: filter across all 10 chapters, live deck profiles, and FAQs
    let cards: Vec<DocCardSpec> = DOC_CARDS
        .iter()
        .copied()
        .filter(|c| card_matches_tokens(c, &tokens))
        .collect();

    let decks: Vec<ProjectedDeckInfo> = all_projected_decks
        .into_iter()
        .filter(|d| deck_matches_tokens(d, &tokens))
        .map(|mut d| {
            // Auto-expand matched deck cards during search so results are immediately readable
            d.expanded = true;
            d
        })
        .collect();

    let faqs: Vec<(FaqSpec, bool)> = FAQ_ITEMS
        .iter()
        .copied()
        .filter(|f| faq_matches_tokens(f, &tokens))
        .map(|f| (f, open_faqs.contains(f.id)))
        .collect();

    let chapters: Vec<ChapterNavProjection> = CHAPTERS
        .iter()
        .copied()
        .map(|spec| {
            let c_hits = cards.iter().filter(|c| c.chapter_id == spec.id).count();
            let f_hits = faqs.iter().filter(|(f, _)| f.chapter_id == spec.id).count();
            let d_hits = if spec.id == "deck_info" { decks.len() } else { 0 };
            let count = c_hits + f_hits + d_hits;
            ChapterNavProjection {
                spec,
                match_count: count,
                has_matches: count > 0,
            }
        })
        .collect();

    let total_matches = cards.len() + decks.len() + faqs.len();
    let matched_chapters = chapters.iter().filter(|c| c.match_count > 0).count();
    let disp_query = truncate_display(&trimmed, 48);
    let search_summary = if total_matches == 0 {
        format!(
            "No matches for '{}' — try 'clipping', 'bias', 'NBSC', 'SID', 'DCD', or 'Developer Mode'",
            disp_query
        )
    } else {
        format!(
            "{} match{} for '{}' across {} chapter{}",
            total_matches,
            if total_matches == 1 { "" } else { "es" },
            disp_query,
            matched_chapters,
            if matched_chapters == 1 { "" } else { "s" }
        )
    };
    let show_deck_section = !decks.is_empty();

    InfoFilterResult {
        active_chapter,
        search_active: true,
        total_matches,
        search_summary,
        show_deck_section,
        chapters,
        cards,
        decks,
        faqs,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_decks() -> Vec<LiveDeckInput> {
        vec![
            LiveDeckInput {
                name: "Pioneer CT-770".to_string(),
                is_active: true,
                is_playback_target: false,
                calibrated: true,
                bypassed: false,
                bias_idx: 1,
                bias_label: "Type II (Chrome)".to_string(),
                bias_spec: "70 µs EQ · ~14.5 kHz nominal".to_string(),
                ceiling_hz: 14600.0,
                age_days: 2,
                expiry_days: 30,
                capstan: "1.0008x (+0.08%)".to_string(),
                wow: "0.11% WRMS".to_string(),
                noise: "-55.4 dBFS".to_string(),
                snr: "48.2 dB".to_string(),
                tbc: "0.08 (Buf: 42 ms)".to_string(),
                tx_gain: "0.94x (-0.5 dB)".to_string(),
                squelch: "-38.5 dBFS".to_string(),
                hpf: "35 Hz (Hum 60 Hz)".to_string(),
                wpctl: "Sink=0.80 / Src=0.72".to_string(),
            },
            LiveDeckInput {
                name: "Tascam 122 MkIII".to_string(),
                is_active: false,
                is_playback_target: false,
                calibrated: false,
                bypassed: false,
                bias_idx: 0,
                bias_label: "Type I (Ferric / Normal)".to_string(),
                bias_spec: "120 µs EQ · ~11.6 kHz nominal".to_string(),
                ceiling_hz: 0.0,
                age_days: 0,
                expiry_days: 30,
                capstan: "--".to_string(),
                wow: "--".to_string(),
                noise: "-- dBFS".to_string(),
                snr: "-- dB".to_string(),
                tbc: "Default (0.12)".to_string(),
                tx_gain: "1.00x (0.0 dB)".to_string(),
                squelch: "-40.0 dBFS".to_string(),
                hpf: "35 Hz (Default)".to_string(),
                wpctl: "Sink=0.80 / Src=0.72".to_string(),
            },
        ]
    }

    #[test]
    fn all_ten_chapters_exist_and_have_populated_content() {
        assert_eq!(CHAPTERS.len(), 10);
        assert_eq!(CHAPTERS.last().unwrap().id, "history");
        let decks = sample_decks();
        let open_d = HashSet::new();
        let open_t = HashSet::new();
        let open_f = HashSet::new();

        for ch in CHAPTERS {
            let res = filter_info_view(ch.id, "", &decks, &open_d, &open_t, &open_f);
            assert_eq!(res.active_chapter.id, ch.id);
            assert!(!res.cards.is_empty(), "chapter {} missing doc cards", ch.id);
            assert!(!res.faqs.is_empty(), "chapter {} missing FAQs", ch.id);
            if ch.id == "deck_info" {
                assert!(res.show_deck_section);
                assert_eq!(res.decks.len(), 2);
            } else {
                assert!(!res.show_deck_section);
                assert!(res.decks.is_empty());
            }
        }
    }

    #[test]
    fn keyword_search_filters_across_chapters_faqs_and_live_decks() {
        let decks = sample_decks();
        let open_d = HashSet::new();
        let open_t = HashSet::new();
        let open_f = HashSet::new();

        for kw in [
            "clipping",
            "bias",
            "NBSC",
            "SID",
            "DCD",
            "Developer Mode",
            "Sharp R10",
            "Pixelvision",
            "Kansas City",
            "history",
            "VBI",
            "Movie Mode",
            "Physics Warning",
            "H-Sync",
            "formats",
        ] {
            let res = filter_info_view("quickstart", kw, &decks, &open_d, &open_t, &open_f);
            assert!(res.search_active);
            assert!(res.total_matches > 0, "expected matches for keyword '{}'", kw);
        }

        let hist_res = filter_info_view("quickstart", "Pixelvision", &decks, &open_d, &open_t, &open_f);
        assert!(hist_res.cards.iter().any(|c| c.chapter_id == "history"));
        assert!(hist_res.faqs.iter().any(|(f, _)| f.chapter_id == "history"));

        let deck_search = filter_info_view("quickstart", "Pioneer", &decks, &open_d, &open_t, &open_f);
        assert!(deck_search.show_deck_section);
        assert_eq!(deck_search.decks.len(), 1);
        assert_eq!(deck_search.decks[0].name, "Pioneer CT-770");

        let empty_search = filter_info_view(
            "quickstart",
            "zzzxxyy_nonexistent_token",
            &decks,
            &open_d,
            &open_t,
            &open_f,
        );
        assert!(empty_search.search_active);
        assert_eq!(empty_search.total_matches, 0);
    }

    #[test]
    fn synthesize_deck_info_handles_calibrated_uncalibrated_expired_and_bypassed() {
        let mut d = sample_decks().remove(0);
        let cal = synthesize_deck_info(&d, true, false);
        assert_eq!(cal.health_tier, "good");
        assert!(cal.status_badge.contains("ACTIVE"));
        assert!(cal.status_badge.contains("CALIBRATED"));
        assert!(cal.health_headline.contains("14.6 kHz"));

        d.age_days = 45;
        let exp = synthesize_deck_info(&d, true, true);
        assert!(exp.expired);
        assert_eq!(exp.health_tier, "warn");
        assert!(exp.status_badge.contains("EXPIRED"));

        d.bypassed = true;
        let byp = synthesize_deck_info(&d, false, false);
        assert_eq!(byp.health_tier, "warn");
        assert!(byp.status_badge.contains("BYPASSED"));

        let uncal = synthesize_deck_info(&sample_decks()[1], false, false);
        assert_eq!(uncal.health_tier, "muted");
        assert!(uncal.status_badge.contains("UNCALIBRATED"));
    }

    #[test]
    fn search_log_debouncer_coalesces_typing_and_deduplicates() {
        let t0 = Instant::now();
        let mut deb = SearchLogDebouncer::new(Duration::from_millis(400));
        deb.record("c", t0);
        deb.record("cl", t0 + Duration::from_millis(80));
        deb.record("clipping", t0 + Duration::from_millis(160));
        assert_eq!(deb.poll_ready(t0 + Duration::from_millis(420)), None);
        assert_eq!(
            deb.poll_ready(t0 + Duration::from_millis(600)),
            Some("clipping".to_string())
        );
        assert_eq!(deb.poll_ready(t0 + Duration::from_millis(900)), None);
    }

    #[test]
    fn matching_faq_ids_and_two_deck_playback_badge_work() {
        let hits = matching_faq_ids("clipping");
        assert!(hits.contains(&"faq_clipping_bass"));
        assert!(matching_faq_ids("   ").is_empty());

        let mut play_target = sample_decks().remove(1);
        play_target.is_playback_target = true;
        play_target.calibrated = true;
        play_target.ceiling_hz = 10400.0;
        let proj = synthesize_deck_info(&play_target, true, false);
        assert!(proj.status_badge.contains("PLAY TARGET"));
        assert!(proj.status_badge.contains("CALIBRATED"));
        assert!(proj.health_headline.contains("10.4 kHz"));
    }

    #[test]
    fn resolve_open_topic_covers_all_studio_deep_links_and_unknown_fallback() {
        let decks = sample_decks();
        let studio_links = [
            ("quickstart", "formats", false),
            ("deck_info", "telemetry", true),
            ("calibration", "", false),
            ("retro_sandbox", "Legacy", false),
            ("retro_sandbox", "Mystery", false),
            ("video_studio", "VBI", false),
            ("video_studio", "Movie Mode", false),
            ("video_studio", "Physics Warning", false),
            ("video_studio", "H-Sync", false),
            ("music_studio", "6581", false),
            ("data_archival", "Bulk", false),
            ("data_archival", "10-Stage", false),
            ("data_archival", "Decode", false),
            ("data_archival", "Export", false),
            ("data_archival", "FSK", false),
        ];

        for (chapter_id, query, expect_tel) in studio_links {
            let res = resolve_open_topic(chapter_id, query, &decks);
            assert_eq!(res.chapter.id, chapter_id, "unexpected chapter for ({}, {})", chapter_id, query);
            assert_eq!(res.is_telemetry_deep_link, expect_tel);
            assert!(!res.used_fallback, "expected valid resolution for ({}, {})", chapter_id, query);
        }

        // Unknown chapter falls back safely to Quickstart without panicking.
        let unk_ch = resolve_open_topic("nonexistent_studio_xyz", "", &decks);
        assert_eq!(unk_ch.chapter.id, "quickstart");
        assert!(unk_ch.used_fallback);
        assert!(unk_ch.fallback_notice.contains("nonexistent_studio_xyz"));

        // Empty chapter ID also falls back cleanly.
        let empty_ch = resolve_open_topic("   ", "", &decks);
        assert_eq!(empty_ch.chapter.id, "quickstart");
        assert!(empty_ch.used_fallback);

        // Unknown query on a valid chapter falls back cleanly to showing that chapter.
        let unk_q = resolve_open_topic("video_studio", "zzzxxyy_unknown_topic", &decks);
        assert_eq!(unk_q.chapter.id, "video_studio");
        assert_eq!(unk_q.effective_query, "");
        assert!(unk_q.used_fallback);
        assert!(unk_q.fallback_notice.contains("Video Studio"));
    }

    #[test]
    fn search_handles_empty_whitespace_special_chars_and_long_queries() {
        let decks = sample_decks();
        let open_d = HashSet::new();
        let open_t = HashSet::new();
        let open_f = HashSet::new();

        for blank in ["", "   \t\n\r  "] {
            let res = filter_info_view("quickstart", blank, &decks, &open_d, &open_t, &open_f);
            assert!(!res.search_active);
            assert_eq!(res.active_chapter.id, "quickstart");
        }

        let special = filter_info_view(
            "quickstart",
            "!@#$%^&*()[]{}<>\\|/~`+=?",
            &decks,
            &open_d,
            &open_t,
            &open_f,
        );
        assert!(special.search_active);
        assert_eq!(special.total_matches, 0);
        assert!(special.search_summary.contains("No matches"));

        let long_utf8 = format!("{} — üñîçødé_unknown", "reely_query_".repeat(26));
        let long_res = filter_info_view("quickstart", &long_utf8, &decks, &open_d, &open_t, &open_f);
        assert!(long_res.search_active);
        assert_eq!(long_res.total_matches, 0);
        assert!(long_res.search_summary.contains('…'));
    }
}
