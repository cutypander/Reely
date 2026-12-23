// Modular interactive Spotlight tutorial engine covering all Reely studios.
// Each track walks users through real UI controls in DRY RUN safety, auto-navigates
// workspaces, and auto-advances when the highlighted control is actually used.

use std::collections::HashSet;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum StepSetup {
    None,
    TransportMonitor,
    TransportRecord,
    VideoCassetteEncode,
    VideoOpticalEncode,
    VideoLive,
    DataText,
    DataExport,
    RetroMystery,
    RetroLegacy,
    PacketsAll,
}

#[derive(Clone, Copy, Debug)]
pub struct TutorialStepSpec {
    pub workspace: &'static str,
    pub setup: StepSetup,
    pub target_id: &'static str,
    pub expected_action: &'static str,
    pub title: &'static str,
    pub body: &'static str,
    pub action_hint: &'static str,
}

#[derive(Clone, Copy, Debug)]
pub struct TutorialTrackSpec {
    pub id: &'static str,
    pub title: &'static str,
    pub subtitle: &'static str,
    pub category: &'static str,
    pub steps: &'static [TutorialStepSpec],
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ActionOutcome {
    Ignored,
    Advanced,
    Completed(&'static str),
}

pub const TUTORIAL_TRACKS: &[TutorialTrackSpec] = &[
    TutorialTrackSpec {
        id: "basics",
        title: "Reely Basics & Top Bar",
        subtitle: "Master volume headroom, top-bar calibration bypass toggle, safe Eject, and the Info manual.",
        category: "FOUNDATIONS",
        steps: &[
            TutorialStepSpec {
                workspace: "dashboard",
                setup: StepSetup::None,
                target_id: "top_volume",
                expected_action: "set_volume",
                title: "Master Volume & Live Headroom %",
                body: "Click or drag inside the 10-segment VOL meter to see the live integer percentage appear. Keeping PC output headroom controlled prevents hardware tape preamps from clipping.",
                action_hint: "Click/drag the VOL meter or press Next",
            },
            TutorialStepSpec {
                workspace: "dashboard",
                setup: StepSetup::None,
                target_id: "top_cal",
                expected_action: "toggle_cal",
                title: "Instant Calibration Bypass Switch",
                body: "The CAL pill toggles deck EQ compensation ON (green) or BYPASSED (neutral). Toggle it when testing raw analog signal pass-through without deleting your measured profile.",
                action_hint: "Click the CAL pill or press Next",
            },
            TutorialStepSpec {
                workspace: "dashboard",
                setup: StepSetup::None,
                target_id: "top_eject",
                expected_action: "trigger_eject",
                title: "Universal Eject & Daemon Cutoff",
                body: "Eject immediately stops active DCD listeners, live 3D CRT playback, and optical streams with a 1.5-second hardware debounce lock (DRY RUN safe during tutorials).",
                action_hint: "Click Eject or press Next",
            },
            TutorialStepSpec {
                workspace: "dashboard",
                setup: StepSetup::None,
                target_id: "nav_info",
                expected_action: "nav_info",
                title: "10-Chapter Built-In Manual & Deck Inspector",
                body: "Open Info anytime to search 10 structured chapters, inspect plain-English & deep telemetry for every registered deck, or browse troubleshooting FAQ and Reely's history.",
                action_hint: "Click Info in the sidebar or press Finish",
            },
        ],
    },
    TutorialTrackSpec {
        id: "transport",
        title: "Audio Routing & Tape Transport",
        subtitle: "Configure isolated Monitor headphones, Deck Mic/Line I/O, Loopback test, and DCD carrier watch.",
        category: "AUDIO I/O",
        steps: &[
            TutorialStepSpec {
                workspace: "tape_transport",
                setup: StepSetup::None,
                target_id: "tt_monitor_station",
                expected_action: "tt_monitor_route",
                title: "Isolated Monitor Station (Feedback-Safe)",
                body: "Left station controls where you hear live tape monitoring. Notice the border card isolating it from Deck I/O — if Monitor matches Play-to-Deck, Feedback Loop Guard blocks pass-through.",
                action_hint: "Cycle the < / > arrows below Monitor or press Next",
            },
            TutorialStepSpec {
                workspace: "tape_transport",
                setup: StepSetup::None,
                target_id: "tt_deck_io_stations",
                expected_action: "",
                title: "Record from Deck & Play to Deck Buses",
                body: "Center Mic pulls tape return audio into your PC Line-In (aim for -6 to -3 dBFS peaks). Right Headphones feed modulated waveforms out to your deck's Line-In.",
                action_hint: "Inspect the dual I/O meters & press Next",
            },
            TutorialStepSpec {
                workspace: "tape_transport",
                setup: StepSetup::TransportMonitor,
                target_id: "tt_loopback_btn",
                expected_action: "tt_loopback",
                title: "6s Cable & Loopback Integrity Test",
                body: "Before committing a 45-minute cassette side, run the 6-second loopback test to measure real cable attenuation and signal-to-noise ratio end-to-end.",
                action_hint: "Click Run Cable / Loopback Test or press Next",
            },
            TutorialStepSpec {
                workspace: "tape_transport",
                setup: StepSetup::TransportRecord,
                target_id: "tt_dcd_toggle",
                expected_action: "tt_dcd",
                title: "Auto-Encode Watch (DCD) & Decode Sound Filter",
                body: "Arm Auto-Encode Watch to automatically capture incoming FSK/NBSC+ carriers to Loop_folder/, and use Decode Sound Filter to soften modem screech on Monitor headphones.",
                action_hint: "Toggle Auto-Encode Watch / Decode Filter or press Finish",
            },
        ],
    },
    TutorialTrackSpec {
        id: "calibration",
        title: "Audio & Deck Calibration",
        subtitle: "Register decks, select Type I/II/IV bias first, run the 4-part sweep, and read EQ curves.",
        category: "HARDWARE",
        steps: &[
            TutorialStepSpec {
                workspace: "calibration",
                setup: StepSetup::None,
                target_id: "cal_deck_bar",
                expected_action: "",
                title: "Active Deck Profile & Single/Two-Deck Split",
                body: "Switch between Single Deck (Rec & Play) or Two-Deck Split (recording on a hi-fi studio deck for portable playback), or click + New Deck and type its name right in the top bar.",
                action_hint: "Review deck mode/name bar & press Next",
            },
            TutorialStepSpec {
                workspace: "calibration",
                setup: StepSetup::None,
                target_id: "cal_bias_bar",
                expected_action: "cal_bias",
                title: "Select Tape Bias Type Before Sweeping",
                body: "Pick Type I (Ferric 120 us), Type II (Chrome 70 us), or Type IV (Metal 70 us) FIRST so Reely evaluates magnetic head saturation and treble emphasis against the right tape chemistry.",
                action_hint: "Click a Tape Bias Type button or press Next",
            },
            TutorialStepSpec {
                workspace: "calibration",
                setup: StepSetup::None,
                target_id: "cal_sweep_btns",
                expected_action: "cal_sweep",
                title: "Two-Step 4-Part Hardware Sweep",
                body: "Press Record on your physical cassette deck, run '1. Play 4-Part Sweep (~13.5s)', rewind to the sweep start, press Play, and click '2. Record 16s Return & Analyze'.",
                action_hint: "Click Step 1 or Step 2 (simulated) or press Next",
            },
            TutorialStepSpec {
                workspace: "calibration",
                setup: StepSetup::None,
                target_id: "cal_curve_panel",
                expected_action: "",
                title: "Reading Green/Red Passband & Pre/De-Emphasis",
                body: "Green traces your clean usable bandwidth; Red shows head roll-off beyond -3 dB. Amber (Pre-Emphasis) and Cyan (De-Emphasis) keep NBSC+ detail sharp without tape saturation.",
                action_hint: "Review the 100 Hz–18 kHz response curves & press Next",
            },
            TutorialStepSpec {
                workspace: "calibration",
                setup: StepSetup::None,
                target_id: "cal_telemetry_btn",
                expected_action: "",
                title: "Inspect Stored Capstan Drift, Wow & DCD Squelch",
                body: "Click '?  Telemetry' for all 9 raw metrics, or visit Info -> Info on Your Deck for a plain-English summary alongside 'Deep Telemetry / Big-Brain Specs'.",
                action_hint: "Click '?  Telemetry' or press Finish",
            },
        ],
    },
    TutorialTrackSpec {
        id: "video",
        title: "NBSC+ Video Studio & 3D CRT",
        subtitle: "Explore the PDS rail, VBI/Movie modes, live physics clamp, 4:3 CRT preview, and 3D receiver.",
        category: "VIDEO STUDIO",
        steps: &[
            TutorialStepSpec {
                workspace: "video_studio",
                setup: StepSetup::VideoCassetteEncode,
                target_id: "vs_pds_rail",
                expected_action: "",
                title: "Primary Display Sidebar (PDS Rail)",
                body: "Switch medium (TAPE / CD / FLOP), workspace mode (ENC / DEC / LIVE), and quick tune badges (W×H, FPS, HPF/LPF, VBI, CH) without cluttering the main canvas.",
                action_hint: "Inspect the left PDS tiles & press Next",
            },
            TutorialStepSpec {
                workspace: "video_studio",
                setup: StepSetup::VideoCassetteEncode,
                target_id: "vs_profile_card",
                expected_action: "",
                title: "Presets, Tape Tier & Movie Mode V1/V2",
                body: "Choose NBSC+ geometry presets (`r10_standard`, `r10_rt_15fps`, `r10_movie_v2`), Tape Tier, Audio Mode (Video-First VBI vs. Music-First Stereo L/R), and Movie Mode V1/V2.",
                action_hint: "Inspect profile options & '?' help icons, then press Next",
            },
            TutorialStepSpec {
                workspace: "video_studio",
                setup: StepSetup::VideoCassetteEncode,
                target_id: "vs_crt_preview",
                expected_action: "",
                title: "480x360 CRT Preview & Physics Telemetry",
                body: "Live 4:3 framing shows Auto-Crop letterbox bars, 9:16 vertical rotation, clean vs. clamped frame rate, bandwidth kHz usage, and carrier purity before you record.",
                action_hint: "Observe live framing telemetry & press Next",
            },
            TutorialStepSpec {
                workspace: "video_studio",
                setup: StepSetup::VideoCassetteEncode,
                target_id: "vs_encode_btn",
                expected_action: "vs_encode",
                title: "Modulate Video -> NBSC+ WAV",
                body: "Click 'Encode -> NBSC+ WAV' to trigger framing physics validation and build an N2 CRC-16 waveform tailored to your cassette tier and active calibration curve.",
                action_hint: "Click Encode -> NBSC+ WAV or press Next",
            },
            TutorialStepSpec {
                workspace: "video_studio",
                setup: StepSetup::VideoLive,
                target_id: "vs_live_stage",
                expected_action: "",
                title: "Interactive 3D Wireframe CRT & Export Shelf",
                body: "In LIVE mode, drag to orbit the 3D CRT monitor and coupled shoebox player, click the circular nav nodes to turn to the 4 side dials or 180 deg behind to browse age-coded Export cassettes.",
                action_hint: "Drag or use the circular nav nodes, then press Finish",
            },
        ],
    },
    TutorialTrackSpec {
        id: "optical",
        title: "Optical Disc (Red Book CD-DA)",
        subtitle: "Switch Video Studio to Optical CD mode, verify 44.1 kHz headroom, burn, and test safe Eject.",
        category: "OPTICAL CD",
        steps: &[
            TutorialStepSpec {
                workspace: "video_studio",
                setup: StepSetup::VideoOpticalEncode,
                target_id: "vs_pds_rail",
                expected_action: "",
                title: "Optical CD-DA Carrier Mode (44.1 kHz)",
                body: "Switching MEDIA to CD unlocks Red Book 44.1 kHz optical bandwidth. Because optical discs have zero magnetic tape hysteresis or azimuth roll-off, physics clamping is bypassed.",
                action_hint: "Note CD highlighted on the PDS rail & press Next",
            },
            TutorialStepSpec {
                workspace: "video_studio",
                setup: StepSetup::VideoOpticalEncode,
                target_id: "vs_profile_card",
                expected_action: "",
                title: "Disc Format Selection (CD-DA vs. Optical NBSC+)",
                body: "Use Red Book CD-DA (44.1 kHz) for lossless PCM masters, or NBSC+ Optical (44.1 kHz) to pack full-bandwidth uncompressed optical video tracks on CD-R or CD-RW.",
                action_hint: "Inspect Disc Format settings & press Next",
            },
            TutorialStepSpec {
                workspace: "video_studio",
                setup: StepSetup::VideoOpticalEncode,
                target_id: "vs_encode_btn",
                expected_action: "vs_encode",
                title: "Queue Red Book Disc Master",
                body: "Triggering optical encode prepares a 16-bit 44.1 kHz DAO image (and triggers the 10-second OS drive settle guard before finalizing optical writes).",
                action_hint: "Click Encode -> NBSC+ WAV or press Next",
            },
            TutorialStepSpec {
                workspace: "video_studio",
                setup: StepSetup::VideoOpticalEncode,
                target_id: "top_eject",
                expected_action: "trigger_eject",
                title: "Safe Hardware Optical Eject (DRY RUN)",
                body: "Top-bar Eject sends an immediate daemon cutoff across optical queues, waits cleanly through the 1.5s drive debounce lock, and retracts virtual media safely.",
                action_hint: "Click Eject or press Finish",
            },
        ],
    },
    TutorialTrackSpec {
        id: "archival",
        title: "Data Archival & FSK Packing",
        subtitle: "Modulate text notes into KCS FSK blocks, pack bulk files, and convert vault WAVs.",
        category: "ARCHIVAL",
        steps: &[
            TutorialStepSpec {
                workspace: "data_archival",
                setup: StepSetup::DataText,
                target_id: "da_mode_rail",
                expected_action: "",
                title: "5-Mode Data & Archival Rail",
                body: "Navigate between TEXT (UTF-8 FSK blocks), BULK (arbitrary multi-file containers), VID (10-stage perceptual crusher), DEC (universal WAV restorer), and EXP (playable WAV exporter).",
                action_hint: "Review the 5 archival stations & press Next",
            },
            TutorialStepSpec {
                workspace: "data_archival",
                setup: StepSetup::DataText,
                target_id: "da_text_editor",
                expected_action: "",
                title: "Text Payload & Block Size (Bytes)",
                body: "Enter or load `.txt`/`.md` notes and pick a Block Size (256 B default; drop to 128 B for creased/worn Type I cassettes so dropouts remain localized).",
                action_hint: "Inspect document input & block stepper, then press Next",
            },
            TutorialStepSpec {
                workspace: "data_archival",
                setup: StepSetup::DataText,
                target_id: "da_action_row",
                expected_action: "da_encode_text",
                title: "Modulate Document -> Kansas City FSK WAV",
                body: "Click 'Encode Text -> FSK WAV' to pack UTF-8 payloads into CRC32-verified 1200 Hz / 2400 Hz KCS audio blocks ready for tape or CD-DA archival.",
                action_hint: "Click Encode Text -> FSK WAV or press Next",
            },
            TutorialStepSpec {
                workspace: "data_archival",
                setup: StepSetup::DataExport,
                target_id: "da_mode_rail",
                expected_action: "",
                title: "Export Standalone Playable .wav Files",
                body: "In EXP mode, Reely converts internal vault containers (`.wav.NBSC_plus.<tag>`) into standard playable `.wav` files while leaving workspace originals untouched.",
                action_hint: "Click Finish to complete archival walkthrough",
            },
        ],
    },
    TutorialTrackSpec {
        id: "music",
        title: "Music Studio (Audio -> MIDI -> SID)",
        subtitle: "Turn modern songs or .mid scores into polyphonic Commodore 64 6581/8580 SID cassette masters.",
        category: "MUSIC · SID",
        steps: &[
            TutorialStepSpec {
                workspace: "media_music",
                setup: StepSetup::None,
                target_id: "ms_source_card",
                expected_action: "",
                title: "Select Modern Audio (.mp3/.flac/.wav) or .mid",
                body: "Pick any digital song or MIDI arrangement from your workspace or import external files to enter the 2-Stage C64 hardware translation pipeline.",
                action_hint: "Review source picker & press Next",
            },
            TutorialStepSpec {
                workspace: "media_music",
                setup: StepSetup::None,
                target_id: "ms_voices_card",
                expected_action: "",
                title: "Hardware Voices: 3-Voice (Safe) vs. 6-Voice (Dual)",
                body: "Use 3-Voice (Safe) for authentic single-SID stock Commodore 64 playback via fast VBI arpeggio packing, or 6-Voice (Dual) / Remapping for dense multi-track mixes.",
                action_hint: "Select a voice mode & press Next",
            },
            TutorialStepSpec {
                workspace: "media_music",
                setup: StepSetup::None,
                target_id: "ms_pipeline_cards",
                expected_action: "",
                title: "Two-Stage Translation Pipeline",
                body: "Block 1 extracts clean polyphonic `.mid` notes into `Translated/`. Block 2 synthesizes 6581/8580 SID register streams at 1 MHz clock timing into `.prg`, `.sid`, or `.wav`.",
                action_hint: "Inspect Block 1 & Block 2 stages & press Next",
            },
            TutorialStepSpec {
                workspace: "media_music",
                setup: StepSetup::None,
                target_id: "ms_output_card",
                expected_action: "",
                title: "Export Results & Record to Cassette",
                body: "Preview translated SID audio directly or export ready-to-record cassette WAVs so vintage hardware and portable players can spin your chiptune mix.",
                action_hint: "Press Finish to complete Music Studio walkthrough",
            },
        ],
    },
    TutorialTrackSpec {
        id: "retro_system",
        title: "Retro Sandbox, Packets & System",
        subtitle: "Safely inspect unknown tapes, boot legacy retro displays, manage SpoolSwitches, and run self-tests.",
        category: "SAFETY & OPS",
        steps: &[
            TutorialStepSpec {
                workspace: "retro_sandbox",
                setup: StepSetup::RetroMystery,
                target_id: "rs_inspect_btn",
                expected_action: "rs_inspect",
                title: "Zero-Auto-Exec Mystery Header Parser",
                body: "Unknown cassette WAVs and disk images never auto-run in Reely. Click '1. Load & Inspect Header' to safely classify file magic, CRC, and payload type in memory first.",
                action_hint: "Click 1. Load & Inspect Header or press Next",
            },
            TutorialStepSpec {
                workspace: "retro_sandbox",
                setup: StepSetup::RetroMystery,
                target_id: "rs_confirm_strip",
                expected_action: "",
                title: "Payload-Locked Manual Confirmation Strip",
                body: "Only actions valid for the verified payload unlock here (Parse Text, Play SID, Extract Files, Boot Game, Decode NBSC, or Play Retro Tape) — preventing wrong-decoder surprises.",
                action_hint: "Review confirmation buttons & press Next",
            },
            TutorialStepSpec {
                workspace: "retro_sandbox",
                setup: StepSetup::RetroLegacy,
                target_id: "rs_retro_tv",
                expected_action: "",
                title: "Inline Retro TV Emulator & VHF Test Dial",
                body: "In Legacy / Games, click Boot / Emulate to power up C64, Atari 800XL, ZX Spectrum, or Apple II graphics inside the cartoon retro TV, and turn VHF while running to cycle test patterns.",
                action_hint: "Inspect the Retro TV viewport & press Next",
            },
            TutorialStepSpec {
                workspace: "packets",
                setup: StepSetup::PacketsAll,
                target_id: "pk_spool_list",
                expected_action: "",
                title: "Core vs. Feature Packs & Tape SpoolSwitches",
                body: "GUI (locked) and CLI (disable-only) stay protected so `--cli` recovery is always safe, while Feature Packs (`NBSC_Plus`, `Data_Archival`, `Music`, `Retro_Box`) install/uninstall freely.",
                action_hint: "Inspect packet states & SpoolSwitches, then press Next",
            },
            TutorialStepSpec {
                workspace: "system",
                setup: StepSetup::None,
                target_id: "sys_selftest_card",
                expected_action: "sys_selftest",
                title: "5-Stage Self-Test & Centralized Activity Logs",
                body: "Run a 5-stage Audio I/O, FSK, NBSC+, Permissions, and Packet Integrity diagnostic, then check the ring-buffer log console below when filing bug reports.",
                action_hint: "Click Run Full Self-Test or press Finish",
            },
        ],
    },
];

pub fn find_track(track_id: &str) -> &'static TutorialTrackSpec {
    TUTORIAL_TRACKS
        .iter()
        .find(|t| t.id == track_id)
        .unwrap_or(&TUTORIAL_TRACKS[0])
}

pub struct TutorialEngine {
    pub active: bool,
    pub track_id: &'static str,
    pub step_idx: usize,
    pub completed_tracks: HashSet<&'static str>,
}

impl TutorialEngine {
    pub fn new() -> Self {
        Self {
            active: false,
            track_id: TUTORIAL_TRACKS[0].id,
            step_idx: 0,
            completed_tracks: HashSet::new(),
        }
    }

    pub fn current_track(&self) -> &'static TutorialTrackSpec {
        find_track(self.track_id)
    }

    pub fn current_step(&self) -> Option<&'static TutorialStepSpec> {
        if !self.active {
            return None;
        }
        self.current_track().steps.get(self.step_idx)
    }

    pub fn start_track(&mut self, track_id: &str) -> &'static TutorialStepSpec {
        let track = find_track(track_id);
        self.active = true;
        self.track_id = track.id;
        self.step_idx = 0;
        &track.steps[0]
    }

    pub fn next_step(&mut self) -> ActionOutcome {
        if !self.active {
            return ActionOutcome::Ignored;
        }
        let track = self.current_track();
        if self.step_idx + 1 < track.steps.len() {
            self.step_idx += 1;
            ActionOutcome::Advanced
        } else {
            let done_id = track.id;
            self.completed_tracks.insert(done_id);
            self.active = false;
            self.step_idx = 0;
            ActionOutcome::Completed(done_id)
        }
    }

    pub fn prev_step(&mut self) -> bool {
        if !self.active || self.step_idx == 0 {
            return false;
        }
        self.step_idx -= 1;
        true
    }

    pub fn stop(&mut self) {
        self.active = false;
        self.step_idx = 0;
    }

    pub fn handle_action(&mut self, action_id: &str) -> ActionOutcome {
        let Some(step) = self.current_step() else {
            return ActionOutcome::Ignored;
        };
        if !step.expected_action.is_empty() && step.expected_action == action_id {
            self.next_step()
        } else {
            ActionOutcome::Ignored
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn all_eight_tracks_have_distinct_steps_and_no_stale_loops() {
        assert_eq!(TUTORIAL_TRACKS.len(), 8);
        let mut seen_ids = HashSet::new();
        for tr in TUTORIAL_TRACKS {
            assert!(seen_ids.insert(tr.id), "duplicate track id {}", tr.id);
            assert!(
                tr.steps.len() >= 4,
                "track {} should have >= 4 meaningful steps",
                tr.id
            );
            // Verify consecutive steps never stay on the exact same control anchor without mode change
            for win in tr.steps.windows(2) {
                let same_anchor = win[0].target_id == win[1].target_id
                    && win[0].workspace == win[1].workspace
                    && win[0].setup == win[1].setup;
                assert!(
                    !same_anchor,
                    "track {} repeats target {} identically back-to-back",
                    tr.id, win[0].target_id
                );
            }
        }
    }

    #[test]
    fn tutorial_engine_navigates_advances_on_actions_and_tracks_completion() {
        let mut eng = TutorialEngine::new();
        assert!(!eng.active);

        let first = eng.start_track("basics");
        assert_eq!(first.target_id, "top_volume");
        assert_eq!(eng.step_idx, 0);

        // Unrelated action is ignored
        assert_eq!(eng.handle_action("nonexistent"), ActionOutcome::Ignored);
        assert_eq!(eng.step_idx, 0);

        // Matching action advances step 1 -> step 2 (`top_cal`)
        assert_eq!(eng.handle_action("set_volume"), ActionOutcome::Advanced);
        assert_eq!(eng.current_step().unwrap().target_id, "top_cal");

        // Back button works and clamps at step 0
        assert!(eng.prev_step());
        assert_eq!(eng.current_step().unwrap().target_id, "top_volume");
        assert!(!eng.prev_step());

        // Complete all remaining steps of "basics"
        assert_eq!(eng.next_step(), ActionOutcome::Advanced);
        assert_eq!(eng.next_step(), ActionOutcome::Advanced);
        assert_eq!(eng.next_step(), ActionOutcome::Advanced);
        assert_eq!(eng.handle_action("nav_info"), ActionOutcome::Completed("basics"));
        assert!(!eng.active);
        assert!(eng.completed_tracks.contains("basics"));

        // Verify archival & music tracks resolve by ID cleanly
        let arch = eng.start_track("archival");
        assert_eq!(arch.workspace, "data_archival");
        eng.stop();
        assert!(!eng.active);
    }
}
