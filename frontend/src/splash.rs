//! Standalone cross-platform CRT splash "bouncer" launcher (`reely-splash`).
//!
//! Renders a frameless, maximized, transparent CRT zoom-in overlay (`ui/splash.slint`),
//! spawns the sibling `reely` binary with `REELY_SPLASH_HANDOFF=1`, holds the spinning
//! reel for at least `REELY_SPLASH_MIN_MS` (`250ms` default) after launch, coordinates
//! window reveal via `REELY_READY` / `SHOW_MAIN` (with a `5000ms` fallback timeout),
//! and exits cleanly after the zoom animation completes.

#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{ChildStdin, Command, ExitStatus, Stdio};
use std::sync::atomic::{AtomicBool, AtomicI32, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use slint::{ComponentHandle, SharedString, Timer, Weak};

include!(concat!(env!("OUT_DIR"), "/splash.rs"));

const DEFAULT_MIN_HOLD_MS: u64 = 250;
const MAX_MIN_HOLD_MS: u64 = 10_000;
const FALLBACK_REVEAL_MS: u64 = 5000;
const ZOOM_REVEAL_DURATION_MS: u64 = 420;
const FADE_REVEAL_DURATION_MS: u64 = 170;
const SHOW_MAIN_LEAD_MS: u64 = 120;
const ERROR_DISPLAY_MS: u64 = 1800;
const HANDOFF_SHOW_CMD: &str = "SHOW_MAIN\n";

#[derive(Clone)]
struct SplashHandoff {
    weak: Weak<SplashWindow>,
    ready_handled: Arc<AtomicBool>,
    reveal_started: Arc<AtomicBool>,
    exit_code: Arc<AtomicI32>,
    child_stdin: Arc<Mutex<Option<ChildStdin>>>,
    launch_started: Instant,
    min_hold_ms: u64,
    no_zoom: bool,
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct SplashConfig {
    no_zoom: bool,
    forwarded_args: Vec<String>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
enum ChildEvent {
    Ready,
    ExitedClean,
    ExitedError(i32),
    ExitedSignaled,
    SpawnFailed(String),
}

fn env_is_truthy(val: &str) -> bool {
    matches!(
        val.trim().to_ascii_lowercase().as_str(),
        "1" | "true" | "yes" | "on"
    )
}

fn env_is_falsy(val: &str) -> bool {
    matches!(
        val.trim().to_ascii_lowercase().as_str(),
        "0" | "false" | "no" | "off"
    )
}

fn detect_reduced_motion_from_env() -> bool {
    if let Ok(v) = std::env::var("REELY_NO_ZOOM") {
        if env_is_truthy(&v) {
            return true;
        }
    }
    if let Ok(v) = std::env::var("REELY_REDUCED_MOTION") {
        if env_is_truthy(&v) {
            return true;
        }
    }
    if let Ok(v) = std::env::var("GTK_ENABLE_ANIMATIONS") {
        if env_is_falsy(&v) {
            return true;
        }
    }
    false
}

fn parse_splash_args<I, S>(args: I, reduced_motion_env: bool) -> SplashConfig
where
    I: IntoIterator<Item = S>,
    S: AsRef<str>,
{
    let mut no_zoom = reduced_motion_env;
    let mut forwarded_args = Vec::new();
    for arg in args.into_iter().skip(1) {
        let s = arg.as_ref();
        if s == "--no-zoom" {
            no_zoom = true;
        } else {
            forwarded_args.push(s.to_string());
        }
    }
    SplashConfig {
        no_zoom,
        forwarded_args,
    }
}

fn resolve_sibling_reely_binary(current_exe: &Path) -> PathBuf {
    let bin_name = format!("reely{}", std::env::consts::EXE_SUFFIX);
    if let Some(dir) = current_exe.parent() {
        dir.join(bin_name)
    } else {
        PathBuf::from(bin_name)
    }
}

fn is_ready_signal_line(line: &str) -> bool {
    line.trim() == "REELY_READY"
}

fn parse_min_hold_ms(raw: Option<&str>) -> u64 {
    raw.and_then(|s| s.trim().parse::<u64>().ok())
        .map(|ms| ms.min(MAX_MIN_HOLD_MS))
        .unwrap_or(DEFAULT_MIN_HOLD_MS)
}

fn compute_hold_delay_ms(elapsed_ms: u64, min_hold_ms: u64) -> u64 {
    min_hold_ms.saturating_sub(elapsed_ms)
}

fn compute_fallback_timeout_ms(min_hold_ms: u64, fallback_ms: u64) -> u64 {
    fallback_ms.max(min_hold_ms)
}

fn compute_show_main_delay_ms(reveal_duration_ms: u64) -> u64 {
    reveal_duration_ms.saturating_sub(SHOW_MAIN_LEAD_MS)
}

fn send_show_main(child_stdin: &Arc<Mutex<Option<ChildStdin>>>) {
    let stdin_opt = child_stdin.lock().ok().and_then(|mut guard| guard.take());
    if let Some(mut stdin) = stdin_opt {
        let _ = stdin.write_all(HANDOFF_SHOW_CMD.as_bytes());
        let _ = stdin.flush();
    }
}

fn classify_exit_status(status: ExitStatus) -> ChildEvent {
    if status.success() {
        ChildEvent::ExitedClean
    } else if let Some(code) = status.code() {
        ChildEvent::ExitedError(code)
    } else {
        ChildEvent::ExitedSignaled
    }
}

#[cfg(test)]
fn compute_target_zoom_scale(
    view_w: f32,
    view_h: f32,
    bezel_aspect: f32,
    cutout_w_ratio: f32,
    cutout_h_ratio: f32,
) -> f32 {
    let base_h = (view_h * 0.43).max(220.0);
    let base_w = base_h * bezel_aspect;
    let scale_x = (view_w / (base_w * cutout_w_ratio).max(1.0)) * 1.1;
    let scale_y = (view_h / (base_h * cutout_h_ratio).max(1.0)) * 1.1;
    scale_x.max(scale_y).max(1.2)
}

fn start_reveal(
    weak: Weak<SplashWindow>,
    reveal_started: Arc<AtomicBool>,
    child_stdin: Arc<Mutex<Option<ChildStdin>>>,
    no_zoom: bool,
    status_lbl: &'static str,
) {
    if reveal_started.swap(true, Ordering::SeqCst) {
        return;
    }
    if let Some(w) = weak.upgrade() {
        w.set_status_text(SharedString::from(status_lbl));
        w.set_revealing(true);
    }
    let wait_ms = if no_zoom {
        FADE_REVEAL_DURATION_MS
    } else {
        ZOOM_REVEAL_DURATION_MS
    };
    let show_delay_ms = compute_show_main_delay_ms(wait_ms);
    let stdin_show = Arc::clone(&child_stdin);
    Timer::single_shot(Duration::from_millis(show_delay_ms), move || {
        send_show_main(&stdin_show);
    });
    Timer::single_shot(Duration::from_millis(wait_ms), move || {
        send_show_main(&child_stdin);
        let _ = slint::quit_event_loop();
    });
}

fn handle_child_event(event: ChildEvent, h: &SplashHandoff) {
    match event {
        ChildEvent::Ready | ChildEvent::ExitedClean => {
            if h.ready_handled.swap(true, Ordering::SeqCst) {
                return;
            }
            let status_lbl = if matches!(event, ChildEvent::Ready) {
                "SIGNAL LOCKED"
            } else {
                "SESSION READY"
            };
            if let Some(w) = h.weak.upgrade() {
                w.set_status_text(SharedString::from(status_lbl));
            }
            let elapsed_ms = h.launch_started.elapsed().as_millis().min(u64::MAX as u128) as u64;
            let remaining = compute_hold_delay_ms(elapsed_ms, h.min_hold_ms);
            if remaining == 0 {
                start_reveal(
                    h.weak.clone(),
                    Arc::clone(&h.reveal_started),
                    Arc::clone(&h.child_stdin),
                    h.no_zoom,
                    status_lbl,
                );
            } else {
                let weak = h.weak.clone();
                let reveal_started = Arc::clone(&h.reveal_started);
                let child_stdin = Arc::clone(&h.child_stdin);
                let no_zoom = h.no_zoom;
                Timer::single_shot(Duration::from_millis(remaining), move || {
                    start_reveal(weak, reveal_started, child_stdin, no_zoom, status_lbl);
                });
            }
        }
        other => {
            h.ready_handled.store(true, Ordering::SeqCst);
            if h.reveal_started.swap(true, Ordering::SeqCst) {
                return;
            }
            send_show_main(&h.child_stdin);
            let (code, title) = match other {
                ChildEvent::ExitedError(c) => {
                    let norm = if c == 0 { 1 } else { c };
                    (norm, format!("LAUNCH FAILED (EXIT {})", norm))
                }
                ChildEvent::ExitedSignaled => (1, "LAUNCH FAILED (SIGNALED)".to_string()),
                ChildEvent::SpawnFailed(msg) => (1, msg),
                ChildEvent::Ready | ChildEvent::ExitedClean => unreachable!(),
            };
            h.exit_code.store(code, Ordering::SeqCst);
            if let Some(w) = h.weak.upgrade() {
                w.set_error_state(true);
                w.set_status_text(SharedString::from(title));
                w.set_detail_text(SharedString::from("CLOSING LAUNCHER..."));
            }
            Timer::single_shot(Duration::from_millis(ERROR_DISPLAY_MS), || {
                let _ = slint::quit_event_loop();
            });
        }
    }
}

fn main() -> Result<(), slint::PlatformError> {
    let cfg = parse_splash_args(std::env::args(), detect_reduced_motion_from_env());
    let min_hold_ms = parse_min_hold_ms(std::env::var("REELY_SPLASH_MIN_MS").ok().as_deref());
    let fallback_ms = compute_fallback_timeout_ms(min_hold_ms, FALLBACK_REVEAL_MS);
    let reely_path = std::env::current_exe()
        .map(|p| resolve_sibling_reely_binary(&p))
        .unwrap_or_else(|_| PathBuf::from(format!("reely{}", std::env::consts::EXE_SUFFIX)));

    let splash = SplashWindow::new()?;
    splash.set_no_zoom(cfg.no_zoom);
    splash.set_status_text(SharedString::from("INITIALIZING REELY..."));
    splash.set_detail_text(SharedString::from("N2 CRC-16 · ANALOG / OPTICAL STUDIO"));

    let ready_handled = Arc::new(AtomicBool::new(false));
    let reveal_started = Arc::new(AtomicBool::new(false));
    let exit_code = Arc::new(AtomicI32::new(0));
    let child_stdin: Arc<Mutex<Option<ChildStdin>>> = Arc::new(Mutex::new(None));
    let launch_started = Instant::now();

    let handoff = SplashHandoff {
        weak: splash.as_weak(),
        ready_handled,
        reveal_started,
        exit_code: Arc::clone(&exit_code),
        child_stdin: Arc::clone(&child_stdin),
        launch_started,
        min_hold_ms,
        no_zoom: cfg.no_zoom,
    };

    let mut reely_cmd = Command::new(&reely_path);
    reely_cmd
        .args(&cfg.forwarded_args)
        .env("REELY_SPLASH_HANDOFF", "1")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        reely_cmd.creation_flags(0x0800_0000);
    }

    match reely_cmd.spawn() {
        Ok(mut child) => {
            if let Ok(mut guard) = child_stdin.lock() {
                *guard = child.stdin.take();
            }

            let h_fb = handoff.clone();
            Timer::single_shot(Duration::from_millis(fallback_ms), move || {
                handle_child_event(ChildEvent::Ready, &h_fb);
            });

            let h_io = handoff.clone();
            let stdout_opt = child.stdout.take();
            std::thread::spawn(move || {
                let mut sent_ready = false;
                if let Some(stdout) = stdout_opt {
                    let mut reader = BufReader::new(stdout);
                    let mut line = String::new();
                    loop {
                        line.clear();
                        match reader.read_line(&mut line) {
                            Ok(0) | Err(_) => break,
                            Ok(_) => {
                                if is_ready_signal_line(&line) {
                                    sent_ready = true;
                                    let h_ready = h_io.clone();
                                    let _ = slint::invoke_from_event_loop(move || {
                                        handle_child_event(ChildEvent::Ready, &h_ready);
                                    });
                                    break;
                                }
                                let mut out = std::io::stdout();
                                let _ = out.write_all(line.as_bytes());
                                let _ = out.flush();
                            }
                        }
                    }
                }
                if !sent_ready {
                    let ev = match child.wait() {
                        Ok(st) => classify_exit_status(st),
                        Err(_) => ChildEvent::ExitedError(1),
                    };
                    let _ = slint::invoke_from_event_loop(move || {
                        handle_child_event(ev, &h_io);
                    });
                }
            });
        }
        Err(err) => {
            handle_child_event(
                ChildEvent::SpawnFailed(format!("SPAWN FAILED ({})", err.kind())),
                &handoff,
            );
        }
    }

    splash.run()?;
    send_show_main(&child_stdin);
    let final_code = exit_code.load(Ordering::SeqCst);
    if final_code != 0 {
        std::process::exit(final_code);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::{
        classify_exit_status, compute_fallback_timeout_ms, compute_hold_delay_ms,
        compute_show_main_delay_ms, compute_target_zoom_scale, is_ready_signal_line,
        parse_min_hold_ms, parse_splash_args, resolve_sibling_reely_binary, send_show_main,
        ChildEvent, DEFAULT_MIN_HOLD_MS, FADE_REVEAL_DURATION_MS, FALLBACK_REVEAL_MS,
        MAX_MIN_HOLD_MS, ZOOM_REVEAL_DURATION_MS,
    };
    use std::io::Read as _;
    use std::path::Path;
    use std::process::{ChildStdin, Command, ExitStatus, Stdio};
    use std::sync::{Arc, Mutex};

    const TEST_BEZEL_ASPECT: f32 = 1620.0 / 1566.0;
    const TEST_CUTOUT_W: f32 = 0.800000;
    const TEST_CUTOUT_H: f32 = 0.630268;

    #[test]
    fn splash_args_consume_no_zoom_and_forward_other_flags() {
        let cfg = parse_splash_args(
            ["reely-splash", "--cli", "--no-zoom", "input.wav", "--verbose"],
            false,
        );
        assert!(cfg.no_zoom);
        assert_eq!(cfg.forwarded_args, vec!["--cli", "input.wav", "--verbose"]);

        let cfg_env = parse_splash_args(["reely-splash", "--preset", "r10"], true);
        assert!(cfg_env.no_zoom);
        assert_eq!(cfg_env.forwarded_args, vec!["--preset", "r10"]);

        let cfg_default = parse_splash_args(["reely-splash"], false);
        assert!(!cfg_default.no_zoom);
        assert!(cfg_default.forwarded_args.is_empty());
    }

    #[test]
    fn sibling_reely_binary_resolves_in_launcher_directory() {
        let p = resolve_sibling_reely_binary(Path::new("/opt/reely/bin/reely-splash"));
        let expected_name = format!("reely{}", std::env::consts::EXE_SUFFIX);
        assert_eq!(p, Path::new("/opt/reely/bin").join(expected_name));
    }

    #[test]
    fn target_zoom_scale_clears_bezel_edges_across_resolutions() {
        for &(vw, vh) in &[
            (1920.0_f32, 1080.0_f32),
            (2560.0, 1440.0),
            (3840.0, 2160.0),
            (3440.0, 1440.0),
            (1280.0, 720.0),
        ] {
            let s = compute_target_zoom_scale(
                vw,
                vh,
                TEST_BEZEL_ASPECT,
                TEST_CUTOUT_W,
                TEST_CUTOUT_H,
            );
            let base_h = (vh * 0.43).max(220.0);
            let base_w = base_h * TEST_BEZEL_ASPECT;
            assert!(
                base_w * TEST_CUTOUT_W * s >= vw * 1.09,
                "cutout width failed to clear {}x{} (scale={})",
                vw,
                vh,
                s
            );
            assert!(
                base_h * TEST_CUTOUT_H * s >= vh * 1.09,
                "cutout height failed to clear {}x{} (scale={})",
                vw,
                vh,
                s
            );
        }
    }

    #[cfg(unix)]
    #[test]
    fn ready_signal_and_exit_classification_work() {
        use std::os::unix::process::ExitStatusExt;

        assert!(is_ready_signal_line("REELY_READY\n"));
        assert!(is_ready_signal_line("  REELY_READY \r\n"));
        assert!(!is_ready_signal_line("INITIALIZING..."));

        assert_eq!(
            classify_exit_status(ExitStatus::from_raw(0)),
            ChildEvent::ExitedClean
        );
        assert_eq!(
            classify_exit_status(ExitStatus::from_raw(7 << 8)),
            ChildEvent::ExitedError(7)
        );
        assert_eq!(
            classify_exit_status(ExitStatus::from_raw(9)),
            ChildEvent::ExitedSignaled
        );
    }

    #[cfg(windows)]
    #[test]
    fn ready_signal_and_exit_classification_work() {
        use std::os::windows::process::ExitStatusExt;

        assert!(is_ready_signal_line("REELY_READY\n"));
        assert!(is_ready_signal_line("  REELY_READY \r\n"));
        assert!(!is_ready_signal_line("INITIALIZING..."));

        assert_eq!(
            classify_exit_status(ExitStatus::from_raw(0)),
            ChildEvent::ExitedClean
        );
        assert_eq!(
            classify_exit_status(ExitStatus::from_raw(7)),
            ChildEvent::ExitedError(7)
        );
    }

    #[test]
    fn min_hold_timer_parsing_and_delay_calculation() {
        assert_eq!(parse_min_hold_ms(None), DEFAULT_MIN_HOLD_MS);
        assert_eq!(DEFAULT_MIN_HOLD_MS, 250);
        assert_eq!(parse_min_hold_ms(Some("")), DEFAULT_MIN_HOLD_MS);
        assert_eq!(parse_min_hold_ms(Some("not-a-number")), DEFAULT_MIN_HOLD_MS);
        assert_eq!(parse_min_hold_ms(Some("0")), 0);
        assert_eq!(parse_min_hold_ms(Some(" 1500 ")), 1500);
        assert_eq!(parse_min_hold_ms(Some("20000")), MAX_MIN_HOLD_MS);

        assert_eq!(compute_hold_delay_ms(0, 250), 250);
        assert_eq!(compute_hold_delay_ms(100, 250), 150);
        assert_eq!(compute_hold_delay_ms(250, 250), 0);
        assert_eq!(compute_hold_delay_ms(400, 250), 0);
    }

    #[test]
    fn fallback_timeout_and_handoff_show_timing() {
        assert_eq!(compute_fallback_timeout_ms(250, FALLBACK_REVEAL_MS), 5000);
        assert_eq!(compute_fallback_timeout_ms(6500, FALLBACK_REVEAL_MS), 6500);

        assert_eq!(compute_show_main_delay_ms(ZOOM_REVEAL_DURATION_MS), 300);
        assert_eq!(compute_show_main_delay_ms(FADE_REVEAL_DURATION_MS), 50);
        assert_eq!(compute_show_main_delay_ms(40), 0);

        let empty_stdin: Arc<Mutex<Option<ChildStdin>>> = Arc::new(Mutex::new(None));
        send_show_main(&empty_stdin);
        assert!(empty_stdin.lock().unwrap().is_none());

        #[cfg(unix)]
        {
            let mut child = Command::new("cat")
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .spawn()
                .expect("spawn cat for SHOW_MAIN pipe test");
            let stdin_arc = Arc::new(Mutex::new(child.stdin.take()));
            let mut stdout = child.stdout.take().expect("cat stdout");
            send_show_main(&stdin_arc);
            // Second call must be an idempotent no-op and stdin handle must be dropped (EOF sent)
            send_show_main(&stdin_arc);
            assert!(stdin_arc.lock().unwrap().is_none());

            let mut received = String::new();
            stdout.read_to_string(&mut received).expect("read SHOW_MAIN");
            let _ = child.wait();
            assert_eq!(received, "SHOW_MAIN\n");
        }
    }
}
