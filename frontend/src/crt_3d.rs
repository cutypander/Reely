use std::f32::consts::PI;
use std::fmt::Write;

#[derive(Clone, Copy)]
pub struct Vec3 {
    pub x: f32,
    pub y: f32,
    pub z: f32,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[allow(dead_code)]
pub enum LightPreset {
    TopLeftStudio,
    Overhead,
    RightRim,
}

#[derive(Clone, Copy)]
pub struct ShadingPresetConfig {
    pub light_dir: Vec3,
    pub hatch_step: f32,
    pub angle_sign: f32,
    pub band_frac: f32,
    pub shade_left_inner: bool,
    pub shade_right_inner: bool,
    pub shade_top_overhang: bool,
}

impl LightPreset {
    pub fn config(self) -> ShadingPresetConfig {
        match self {
            LightPreset::TopLeftStudio => ShadingPresetConfig {
                light_dir: Vec3::new(-0.42, 0.58, 0.70).normalized(),
                hatch_step: 0.026,
                angle_sign: 1.0,
                band_frac: 0.24,
                shade_left_inner: true,
                shade_right_inner: false,
                shade_top_overhang: true,
            },
            LightPreset::Overhead => ShadingPresetConfig {
                light_dir: Vec3::new(0.0, 0.88, 0.48).normalized(),
                hatch_step: 0.025,
                angle_sign: 1.0,
                band_frac: 0.28,
                shade_left_inner: true,
                shade_right_inner: true,
                shade_top_overhang: true,
            },
            LightPreset::RightRim => ShadingPresetConfig {
                light_dir: Vec3::new(0.62, 0.42, 0.66).normalized(),
                hatch_step: 0.026,
                angle_sign: -1.0,
                band_frac: 0.24,
                shade_left_inner: false,
                shade_right_inner: true,
                shade_top_overhang: true,
            },
        }
    }
}

impl Vec3 {
    pub const fn new(x: f32, y: f32, z: f32) -> Self {
        Self { x, y, z }
    }

    pub fn normalized(self) -> Self {
        let len = (self.x * self.x + self.y * self.y + self.z * self.z).sqrt().max(1e-5);
        Self::new(self.x / len, self.y / len, self.z / len)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ShelfTapeVisual {
    pub tier: u8,
    pub variant_hash: u32,
}

pub struct CrtProjectedLayers {
    pub grid_inner: String,
    pub grid_outer: String,
    pub axis_x: String,
    pub axis_y: String,
    pub axis_z: String,
    pub back_edges: String,
    pub faces_lit: String,
    pub faces_mid: String,
    pub faces_dim: String,
    pub faces_deck: String,
    pub faces_shoebox: String,
    pub faces_shoebox_recess: String,
    pub cabinet_edges: String,
    pub specular_edges: String,
    pub screen_backing: String,
    pub screen_grid: String,
    pub screen_frame: String,
    pub controls_edges: String,
    pub knob_caps: String,
    pub knob_notches: String,
    pub engravings: String,
    pub accent_edges: String,
    pub phosphor_trace: String,
    pub flip_discs: String,
    pub screen_text: String,
    pub screen_fx: String,
    pub screen_err: String,
    pub btn_ripples: String,
    pub led_pwr: String,
    pub led_sig: String,
    pub led_dcd: String,
    pub led_pwr_glow: String,
    pub led_sig_glow: String,
    pub led_dcd_glow: String,
    pub crack_edges: String,
    pub bandaid_fill: String,
    pub bandaid_edges: String,
    pub hand_fill: String,
    pub hand_detail: String,
    pub hand_wire: String,
    pub hatch_lines: String,
    pub shelf_grey_fill: String,
    pub shelf_grey_accent: String,
    pub shelf_yellow_fill: String,
    pub shelf_yellow_accent: String,
    pub shelf_blue_fill: String,
    pub shelf_blue_accent: String,
    pub shelf_red_fill: String,
    pub shelf_red_accent: String,
    pub shelf_shade_light: String,
    pub shelf_shade_dark: String,
    pub shelf_user_text: String,
    pub shelf_cal_fill: String,
    pub shelf_cal_accent: String,
    pub shelf_cal_text: String,
    pub shelf_sel_fill: String,
    pub shelf_sel_accent: String,
    pub shelf_sel_text: String,
    pub shelf_sel_tier: i32,
    pub shelf_sel_shade: i32,
    pub shelf_visible: bool,
    pub phantom_tape_wire: String,
    pub phantom_tape_detail: String,
    pub joy_fill: String,
    pub joy_wire: String,
    pub joy_accent: String,
    pub stage_opacity: f32,
    pub snake_active: bool,
    pub snake_rebinding: bool,
    pub screen_center: (f32, f32),
    pub screen_size: (f32, f32),
    pub screen_cos: f32,
    pub yaw_deg: f32,
    pub video_overlay_vis: bool,
    pub knob1_rect: (f32, f32, f32, f32),
    pub knob2_rect: (f32, f32, f32, f32),
    pub knob3_rect: (f32, f32, f32, f32),
    pub knob4_rect: (f32, f32, f32, f32),
    pub slot_rect: (f32, f32, f32, f32),
    pub cd_slot_rect: (f32, f32, f32, f32),
    pub pwr_rect: (f32, f32, f32, f32),
    pub svc_rect: (f32, f32, f32, f32),
    pub vbi_rect: (f32, f32, f32, f32),
    pub deck_btn1_rect: (f32, f32, f32, f32),
    pub deck_btn2_rect: (f32, f32, f32, f32),
    pub deck_btn3_rect: (f32, f32, f32, f32),
    pub disp_rect: (f32, f32, f32, f32),
    pub slap_rect: (f32, f32, f32, f32),
    pub front_btn_quads: Vec<(usize, [(f32, f32); 4])>,
    pub shelf_quads: Vec<(usize, [(f32, f32); 4])>,
    pub pwr_pulse: f32,
    pub sync_tear: f32,
    pub screen_fade: f32,
    pub bsod_active: bool,
    pub power_on: bool,
    pub side_view: bool,
    pub view_mode: i32,
    pub right_vis: bool,
    pub front_vis: bool,
    pub right_panel_vis: bool,
    pub deck_top_vis: bool,
    pub deck_front_vis: bool,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SnakeScreen {
    MainMenu,
    Options,
    Playing,
}

pub struct SnakeGame {
    pub active: bool,
    pub screen: SnakeScreen,
    pub menu_cursor: usize,
    pub options_cursor: usize,
    pub wall_wrap: bool,
    pub fruit_count: usize,
    pub key_up: String,
    pub key_down: String,
    pub key_left: String,
    pub key_right: String,
    pub rebinding_slot: Option<usize>,
    pub cells: Vec<(i32, i32)>,
    pub dir: (i32, i32),
    pub next_dir: (i32, i32),
    pub queued_dir: Option<(i32, i32)>,
    pub foods: Vec<(i32, i32)>,
    pub score: u32,
    pub high_score: u32,
    pub game_over: bool,
    pub paused: bool,
    move_accum: f32,
    rng_state: u32,
}

impl SnakeGame {
    pub const COLS: i32 = 18;
    pub const ROWS: i32 = 12;

    pub fn new() -> Self {
        Self {
            active: false,
            screen: SnakeScreen::MainMenu,
            menu_cursor: 0,
            options_cursor: 0,
            wall_wrap: false,
            fruit_count: 1,
            key_up: "UP".to_string(),
            key_down: "DOWN".to_string(),
            key_left: "LEFT".to_string(),
            key_right: "RIGHT".to_string(),
            rebinding_slot: None,
            cells: vec![(9, 6), (8, 6), (7, 6), (6, 6)],
            dir: (1, 0),
            next_dir: (1, 0),
            queued_dir: None,
            foods: vec![(14, 6)],
            score: 0,
            high_score: 0,
            game_over: false,
            paused: false,
            move_accum: 0.0,
            rng_state: 0x5A17_9C31,
        }
    }

    pub fn open_menu(&mut self, seed: u32) {
        self.active = true;
        self.screen = SnakeScreen::MainMenu;
        self.menu_cursor = 0;
        self.options_cursor = 0;
        self.rebinding_slot = None;
        self.game_over = false;
        self.paused = false;
        self.rng_state = seed.max(1);
    }

    pub fn start_round(&mut self, seed: u32) {
        self.active = true;
        self.screen = SnakeScreen::Playing;
        self.game_over = false;
        self.paused = false;
        self.rebinding_slot = None;
        self.score = 0;
        self.cells = vec![(9, 6), (8, 6), (7, 6), (6, 6)];
        self.dir = (1, 0);
        self.next_dir = (1, 0);
        self.queued_dir = None;
        self.move_accum = 0.0;
        self.rng_state = seed.max(1);
        self.foods.clear();
        self.ensure_foods();
    }

    fn next_rand(&mut self) -> u32 {
        let mut x = self.rng_state.max(1);
        x ^= x << 13;
        x ^= x >> 17;
        x ^= x << 5;
        self.rng_state = x.max(1);
        x
    }

    fn spawn_one_food(&mut self) -> Option<(i32, i32)> {
        for _ in 0..96 {
            let r = self.next_rand();
            let gx = (r % Self::COLS as u32) as i32;
            let gy = ((r >> 8) % Self::ROWS as u32) as i32;
            let pos = (gx, gy);
            if !self.cells.contains(&pos) && !self.foods.contains(&pos) {
                return Some(pos);
            }
        }
        for gy in 0..Self::ROWS {
            for gx in 0..Self::COLS {
                let pos = (gx, gy);
                if !self.cells.contains(&pos) && !self.foods.contains(&pos) {
                    return Some(pos);
                }
            }
        }
        None
    }

    pub fn ensure_foods(&mut self) {
        self.foods.truncate(self.fruit_count);
        while self.foods.len() < self.fruit_count {
            if let Some(pos) = self.spawn_one_food() {
                self.foods.push(pos);
            } else {
                break;
            }
        }
    }

    pub fn cycle_fruit_count(&mut self, delta: i32) {
        const OPTIONS: [usize; 4] = [1, 2, 3, 5];
        let cur_idx = OPTIONS.iter().position(|&v| v == self.fruit_count).unwrap_or(0) as i32;
        let next_idx = (cur_idx + delta).rem_euclid(OPTIONS.len() as i32) as usize;
        self.fruit_count = OPTIONS[next_idx];
    }

    pub fn reset_keybinds(&mut self) {
        self.key_up = "UP".to_string();
        self.key_down = "DOWN".to_string();
        self.key_left = "LEFT".to_string();
        self.key_right = "RIGHT".to_string();
        self.rebinding_slot = None;
    }

    pub fn key_display(&self, slot: usize) -> String {
        if self.rebinding_slot == Some(slot) {
            return "PRESS ANY KEY...".to_string();
        }
        let has = |k: &str| {
            self.key_up == k || self.key_down == k || self.key_left == k || self.key_right == k
        };
        match slot {
            0 => {
                if self.key_up == "UP" && !has("W") {
                    "UP/W".to_string()
                } else {
                    self.key_up.clone()
                }
            }
            1 => {
                if self.key_down == "DOWN" && !has("S") {
                    "DN/S".to_string()
                } else {
                    self.key_down.clone()
                }
            }
            2 => {
                if self.key_left == "LEFT" && !has("A") {
                    "LT/A".to_string()
                } else {
                    self.key_left.clone()
                }
            }
            _ => {
                if self.key_right == "RIGHT" && !has("D") {
                    "RT/D".to_string()
                } else {
                    self.key_right.clone()
                }
            }
        }
    }

    pub fn bind_key(&mut self, slot: usize, raw_token: &str) {
        let tok = raw_token.trim().to_ascii_uppercase();
        if tok.is_empty() || tok == "ESC" {
            self.rebinding_slot = None;
            return;
        }
        if tok == "ENTER" {
            return;
        }
        let allowed_named = matches!(
            tok.as_str(),
            "UP" | "DOWN" | "LEFT" | "RIGHT" | "SPACE" | "TAB" | "BACKSPACE"
        );
        let allowed_char = tok.len() == 1 && tok.as_bytes()[0].is_ascii_graphic();
        if !allowed_named && !allowed_char {
            return;
        }
        let prev = match slot {
            0 => self.key_up.clone(),
            1 => self.key_down.clone(),
            2 => self.key_left.clone(),
            _ => self.key_right.clone(),
        };
        if slot != 0 && self.key_up == tok {
            self.key_up = prev.clone();
        }
        if slot != 1 && self.key_down == tok {
            self.key_down = prev.clone();
        }
        if slot != 2 && self.key_left == tok {
            self.key_left = prev.clone();
        }
        if slot != 3 && self.key_right == tok {
            self.key_right = prev;
        }
        match slot {
            0 => self.key_up = tok,
            1 => self.key_down = tok,
            2 => self.key_left = tok,
            _ => self.key_right = tok,
        }
        self.rebinding_slot = None;
    }

    pub fn resolve_key_action(&self, raw_token: &str) -> Option<&'static str> {
        let tok = raw_token.trim().to_ascii_uppercase();
        if tok.is_empty() {
            return None;
        }
        if tok == self.key_up {
            return Some("up");
        }
        if tok == self.key_down {
            return Some("down");
        }
        if tok == self.key_left {
            return Some("left");
        }
        if tok == self.key_right {
            return Some("right");
        }
        let has = |k: &str| {
            self.key_up == k || self.key_down == k || self.key_left == k || self.key_right == k
        };
        if self.key_up == "UP" && tok == "W" && !has("W") {
            return Some("up");
        }
        if self.key_down == "DOWN" && tok == "S" && !has("S") {
            return Some("down");
        }
        if self.key_left == "LEFT" && tok == "A" && !has("A") {
            return Some("left");
        }
        if self.key_right == "RIGHT" && tok == "D" && !has("D") {
            return Some("right");
        }
        match tok.as_str() {
            "ENTER" | "SPACE" => Some("a"),
            "ESC" => Some("b"),
            "P" if self.screen == SnakeScreen::Playing => Some("b"),
            _ => None,
        }
    }

    pub fn queue_dir(&mut self, d: (i32, i32)) {
        if d == (0, 0) {
            return;
        }
        if self.next_dir == self.dir {
            if !(d.0 == -self.dir.0 && d.1 == -self.dir.1) && d != self.dir {
                self.next_dir = d;
            }
        } else if self.queued_dir.is_none()
            && !(d.0 == -self.next_dir.0 && d.1 == -self.next_dir.1)
            && d != self.next_dir
        {
            self.queued_dir = Some(d);
        }
    }

    pub fn tick(&mut self, dt: f32, boosted: bool) {
        if !self.active
            || self.screen != SnakeScreen::Playing
            || self.game_over
            || self.paused
            || self.cells.is_empty()
        {
            return;
        }
        let step_iv = if boosted {
            0.068
        } else {
            (0.155 - self.score as f32 * 0.003).max(0.075)
        };
        self.move_accum += dt;
        while self.move_accum >= step_iv {
            self.move_accum -= step_iv;
            self.dir = self.next_dir;
            if let Some(q) = self.queued_dir.take() {
                self.next_dir = q;
            }
            let head = self.cells[0];
            let mut nx = head.0 + self.dir.0;
            let mut ny = head.1 + self.dir.1;
            if nx < 0 || nx >= Self::COLS || ny < 0 || ny >= Self::ROWS {
                if self.wall_wrap {
                    nx = nx.rem_euclid(Self::COLS);
                    ny = ny.rem_euclid(Self::ROWS);
                } else {
                    self.game_over = true;
                    self.high_score = self.high_score.max(self.score);
                    return;
                }
            }
            let new_head = (nx, ny);
            let eaten_idx = self.foods.iter().position(|&f| f == new_head);
            let eating = eaten_idx.is_some();
            let check_len = if eating { self.cells.len() } else { self.cells.len().saturating_sub(1) };
            if self.cells[..check_len].contains(&new_head) {
                self.game_over = true;
                self.high_score = self.high_score.max(self.score);
                return;
            }
            self.cells.insert(0, new_head);
            if let Some(fi) = eaten_idx {
                self.foods.swap_remove(fi);
                self.score += 1;
                self.high_score = self.high_score.max(self.score);
                self.ensure_foods();
            } else {
                self.cells.pop();
            }
        }
    }
}

pub struct Crt3dState {
    pub yaw: f32,
    pub pitch: f32,
    pub zoom: f32,
    pub cam_pan_x: f32,
    pub cam_pan_y: f32,
    pub target_yaw: f32,
    pub target_pitch: f32,
    pub target_zoom: f32,
    pub vel_yaw: f32,
    pub vel_pitch: f32,
    pub dragging: bool,
    #[allow(dead_code)]
    pub free_orbit_enabled: bool,
    pub view_mode: i32, // -1: Shoebox left, 0: CRT center, +1: CRT right dials
    pub side_anim_active: bool,
    pub side_anim_t: f32,
    pub side_from_yaw: f32,
    pub side_from_pitch: f32,
    pub side_from_pan_x: f32,
    pub side_from_pan_y: f32,
    pub side_from_zoom: f32,
    pub flap_angle_deg: f32,
    pub cartridge_insert: f32,
    pub phosphor_phase: f32,
    pub knob1_norm: f32,
    pub knob2_norm: f32,
    pub knob3_norm: f32,
    pub knob4_norm: f32,
    pub trim_val: i32,
    pub cd_rate: f32,
    pub is_cd: bool,
    pub shelf_labels: Vec<String>,
    pub shelf_visuals: Vec<ShelfTapeVisual>,
    pub shelf_cal_count: usize,
    pub shelf_slides: Vec<f32>,
    pub shelf_selected: Option<usize>,
    pub shelf_page: usize,
    pub shelf_tier: i32,
    pub slot_open: bool,
    pub cd_tray_open: bool,
    pub cd_tray_slide: f32,
    pub status_code: &'static str,
    pub buf_ms: i32,
    pub live_streaming: bool,
    pub live_dcd_armed: bool,
    pub live_lock_mode: String,
    pub live_paused: bool,
    pub video_active: bool,
    pub media_fuzz_t: f32,
    pub media_fuzz_pending_front: bool,
    pub has_real_live_frame: bool,
    pub stage_fade_t: f32,
    pub acquire_t: f32,
    pub acquire_dur: f32,
    pub last_term_sig: String,
    pub term_type_elapsed: f32,
    pub performance_mode: bool,
    pub crt_scanlines_glow: bool,
    pub reduced_motion: bool,
    pub light_preset: LightPreset,
    pub light_dir: Vec3,
    pub power_on: bool,
    pub power_press: f32,
    pub power_pulse: f32,
    pub btn_ripples: [f32; 6],
    pub soft_reset_t: f32,
    pub soft_reset_typed: bool,
    pub always_bluescreen: bool,
    pub slap_triggers_bsod: bool,
    pub bsod_t: f32,
    pub bsod_typed_reset: bool,
    pub slap_roll_counter: u32,
    pub slap_t: f32,
    pub slap_typed_reset: bool,
    pub sync_tear: f32,
    pub snake: SnakeGame,
    pub snake_slap_eject_pending: bool,
    pub joy_spawn_t: f32,
    pub joy_fall_active: bool,
    pub joy_fall_t: f32,
    pub joy_pos: Vec3,
    pub joy_vel: Vec3,
    pub joy_rot: Vec3,
    pub joy_ang_vel: Vec3,
    pub stick_tilt_x: f32,
    pub stick_tilt_y: f32,
    pub btn_a_press: f32,
    pub btn_b_press: f32,
    pub snake_boost_t: f32,
    pub snake_boot_active: bool,
    pub snake_boot_t: f32,
    pub snake_boot_play_triggered: bool,
    pub snake_boot_flash_triggered: bool,
    pub phantom_tape_loaded: bool,
    pub phantom_eject_t: f32,
    pub takeover_fuzz_t: f32,
    pub throw_roll_counter: u32,
    pub env_shake_t: f32,
    pub env_shake_seed: u32,
}

impl Crt3dState {
    pub const HERO_YAW: f32 = 0.0;
    pub const HERO_PITCH: f32 = 0.0;
    pub const HERO_ZOOM: f32 = 1.0;
    pub const SNAKE_PITCH: f32 = 0.14;
    pub const SNAKE_PAN_Y: f32 = -0.18;
    pub const SNAKE_ZOOM: f32 = 0.78;
    pub const LEFT_YAW: f32 = -0.50; // ~-28.6 deg raised tabletop focus on combo deck
    pub const LEFT_PITCH: f32 = 0.30; // ~17.2 deg downward tilt
    pub const LEFT_PAN_X: f32 = -1.26;
    pub const LEFT_PAN_Y: f32 = -0.46;
    pub const LEFT_ZOOM: f32 = 1.42;
    pub const SIDE_YAW: f32 = 1.34; // Focus on CRT right-side video dials
    pub const SHELF_YAW: f32 = PI; // 180 deg turn-around to Rear Cassette Shelf ("Mini Albums")
    pub const SHELF_PITCH: f32 = 0.04;
    pub const SHELF_TIER2_PAN_Y: f32 = 0.28;
    pub const FOV_DEG: f32 = 60.0;
    pub const NEAR_PLANE: f32 = 0.5;
    pub const FAR_PLANE: f32 = 12.0;
    pub const CAM_DIST: f32 = 2.15;

    pub fn new() -> Self {
        Self {
            yaw: Self::HERO_YAW,
            pitch: Self::HERO_PITCH,
            zoom: Self::HERO_ZOOM,
            cam_pan_x: 0.0,
            cam_pan_y: 0.0,
            target_yaw: Self::HERO_YAW,
            target_pitch: Self::HERO_PITCH,
            target_zoom: Self::HERO_ZOOM,
            vel_yaw: 0.0,
            vel_pitch: 0.0,
            dragging: false,
            free_orbit_enabled: false,
            view_mode: 0,
            side_anim_active: false,
            side_anim_t: 0.0,
            side_from_yaw: Self::HERO_YAW,
            side_from_pitch: Self::HERO_PITCH,
            side_from_pan_x: 0.0,
            side_from_pan_y: 0.0,
            side_from_zoom: Self::HERO_ZOOM,
            flap_angle_deg: 18.0,
            cartridge_insert: 0.35,
            phosphor_phase: 0.0,
            knob1_norm: 0.0,
            knob2_norm: 0.5,
            knob3_norm: 0.5,
            knob4_norm: 0.5,
            trim_val: 0,
            cd_rate: 2.4,
            is_cd: false,
            shelf_labels: Vec::new(),
            shelf_visuals: Vec::new(),
            shelf_cal_count: 3,
            shelf_slides: Vec::new(),
            shelf_selected: None,
            shelf_page: 0,
            shelf_tier: 0,
            slot_open: false,
            cd_tray_open: false,
            cd_tray_slide: 0.0,
            status_code: "STBY",
            buf_ms: 0,
            live_streaming: false,
            live_dcd_armed: false,
            live_lock_mode: "standby".to_string(),
            live_paused: false,
            video_active: false,
            media_fuzz_t: 1.0,
            media_fuzz_pending_front: false,
            has_real_live_frame: false,
            stage_fade_t: 0.0,
            acquire_t: 1.0,
            acquire_dur: 0.22,
            last_term_sig: String::new(),
            term_type_elapsed: 10.0,
            performance_mode: false,
            crt_scanlines_glow: true,
            reduced_motion: false,
            light_preset: LightPreset::TopLeftStudio,
            light_dir: LightPreset::TopLeftStudio.config().light_dir,
            power_on: true,
            power_press: 0.0,
            power_pulse: 0.0,
            btn_ripples: [1.0; 6],
            soft_reset_t: 1.0,
            soft_reset_typed: true,
            always_bluescreen: false,
            slap_triggers_bsod: false,
            bsod_t: 1.0,
            bsod_typed_reset: true,
            slap_roll_counter: 0,
            slap_t: 1.0,
            slap_typed_reset: true,
            sync_tear: 0.0,
            snake: SnakeGame::new(),
            snake_slap_eject_pending: false,
            joy_spawn_t: 1.0,
            joy_fall_active: false,
            joy_fall_t: 1.0,
            joy_pos: Vec3::new(0.0, -0.82, 0.90),
            joy_vel: Vec3::new(0.0, 0.0, 0.0),
            joy_rot: Vec3::new(0.0, 0.0, 0.0),
            joy_ang_vel: Vec3::new(0.0, 0.0, 0.0),
            stick_tilt_x: 0.0,
            stick_tilt_y: 0.0,
            btn_a_press: 0.0,
            btn_b_press: 0.0,
            snake_boost_t: 0.0,
            snake_boot_active: false,
            snake_boot_t: 1.0,
            snake_boot_play_triggered: true,
            snake_boot_flash_triggered: true,
            phantom_tape_loaded: false,
            phantom_eject_t: 1.0,
            takeover_fuzz_t: 1.0,
            throw_roll_counter: 0,
            env_shake_t: 1.0,
            env_shake_seed: 1,
        }
    }

    #[allow(dead_code)]
    pub fn set_light_preset(&mut self, preset: LightPreset) {
        self.light_preset = preset;
        self.light_dir = preset.config().light_dir;
    }

    #[allow(dead_code)]
    pub fn set_free_orbit(&mut self, enabled: bool) {
        self.free_orbit_enabled = enabled;
        if !enabled {
            self.dragging = false;
        }
    }

    pub fn apply_appearance_settings(
        &mut self,
        crt_scanlines_glow: bool,
        reduced_motion: bool,
        performance_mode: bool,
        always_bluescreen: bool,
    ) {
        self.crt_scanlines_glow = crt_scanlines_glow;
        self.reduced_motion = reduced_motion;
        self.performance_mode = performance_mode;
        self.always_bluescreen = always_bluescreen;
        if reduced_motion {
            self.stage_fade_t = 1.0;
            self.env_shake_t = 1.0;
            self.sync_tear = 0.0;
            self.vel_yaw = 0.0;
            self.vel_pitch = 0.0;
        }
    }

    pub fn reconcile_shelf_selection(&mut self, new_len: usize, new_pages: usize) {
        self.shelf_slides.resize(new_len, 0.0);
        let max_page = new_pages.max(1) - 1;
        if self.shelf_page > max_page {
            self.shelf_page = max_page;
        }
        if let Some(idx) = self.shelf_selected {
            if idx >= new_len {
                self.shelf_selected = None;
            }
        }
    }

    pub fn set_dragging(&mut self, dragging: bool) {
        if !self.free_orbit_enabled {
            self.dragging = false;
            return;
        }
        self.dragging = dragging;
        if dragging {
            self.side_anim_active = false;
        }
    }

    pub fn orbit_drag(&mut self, dx_px: f32, dy_px: f32) {
        if !self.free_orbit_enabled {
            return;
        }
        self.side_anim_active = false;
        let dyaw = dx_px * 0.0085;
        let dpitch = dy_px * 0.0075;
        if self.view_mode == 2 {
            self.target_yaw = (self.target_yaw + dyaw).clamp(Self::SHELF_YAW - 0.50, Self::SHELF_YAW + 0.50);
        } else {
            self.target_yaw = (self.target_yaw + dyaw).clamp(-1.45, 1.48);
        }
        self.target_pitch = (self.target_pitch + dpitch).clamp(-0.65, 0.72);
        self.vel_yaw = dyaw * 0.40;
        self.vel_pitch = dpitch * 0.40;
    }

    pub fn zoom_delta(&mut self, steps: f32) {
        self.target_zoom = (self.target_zoom + steps * 0.09).clamp(0.85, 1.65);
    }

    pub fn reset_camera(&mut self) {
        self.view_mode = 0;
        self.side_anim_active = false;
        self.cam_pan_y = 0.0;
        self.target_yaw = Self::HERO_YAW;
        self.target_pitch = Self::HERO_PITCH;
        self.target_zoom = Self::HERO_ZOOM;
    }

    pub fn step_view(&mut self, dir: i32) {
        self.view_mode = (self.view_mode + dir).clamp(-1, 1);
        self.side_from_yaw = self.yaw;
        self.side_from_pitch = self.pitch;
        self.side_from_pan_x = self.cam_pan_x;
        self.side_from_pan_y = self.cam_pan_y;
        self.side_from_zoom = self.zoom;
        self.side_anim_t = 0.0;
        self.side_anim_active = true;
        self.vel_yaw = 0.0;
        self.vel_pitch = 0.0;
    }

    pub fn toggle_rear_shelf(&mut self) {
        self.view_mode = if self.view_mode == 2 { 0 } else { 2 };
        self.shelf_tier = 0;
        self.side_from_yaw = self.yaw;
        self.side_from_pitch = self.pitch;
        self.side_from_pan_x = self.cam_pan_x;
        self.side_from_pan_y = self.cam_pan_y;
        self.side_from_zoom = self.zoom;
        self.side_anim_t = 0.0;
        self.side_anim_active = true;
        self.vel_yaw = 0.0;
        self.vel_pitch = 0.0;
    }

    pub fn set_shelf_tier(&mut self, tier: i32) {
        self.shelf_tier = tier.clamp(0, 1);
        self.side_from_yaw = self.yaw;
        self.side_from_pitch = self.pitch;
        self.side_from_pan_x = self.cam_pan_x;
        self.side_from_pan_y = self.cam_pan_y;
        self.side_from_zoom = self.zoom;
        self.side_anim_t = 0.0;
        self.side_anim_active = true;
        self.vel_yaw = 0.0;
        self.vel_pitch = 0.0;
    }

    pub fn point_in_quad(px: f32, py: f32, q: &[(f32, f32); 4]) -> bool {
        fn in_tri(px: f32, py: f32, a: (f32, f32), b: (f32, f32), c: (f32, f32)) -> bool {
            let d1 = (px - b.0) * (a.1 - b.1) - (a.0 - b.0) * (py - b.1);
            let d2 = (px - c.0) * (b.1 - c.1) - (b.0 - c.0) * (py - c.1);
            let d3 = (px - a.0) * (c.1 - a.1) - (c.0 - a.0) * (py - a.1);
            let has_neg = (d1 < 0.0) || (d2 < 0.0) || (d3 < 0.0);
            let has_pos = (d1 > 0.0) || (d2 > 0.0) || (d3 > 0.0);
            !(has_neg && has_pos)
        }
        in_tri(px, py, q[0], q[1], q[2]) || in_tri(px, py, q[0], q[2], q[3])
    }

    pub fn toggle_side_view(&mut self) {
        let dir = if self.view_mode == 1 { -1 } else { 1 };
        self.step_view(dir);
    }

    pub fn toggle_power(&mut self) {
        self.power_on = !self.power_on;
        self.power_press = 1.0;
        self.power_pulse = 0.0;
        self.btn_ripples[0] = 0.0;
    }

    pub fn trigger_btn_ripple(&mut self, idx: usize) {
        if idx < self.btn_ripples.len() {
            self.btn_ripples[idx] = 0.0;
        }
    }

    pub fn toggle_cd_tray(&mut self) {
        self.cd_tray_open = !self.cd_tray_open;
    }

    pub fn trigger_acquire(&mut self) {
        self.acquire_dur = 0.42 + (self.buf_ms.clamp(0, 120) as f32 / 120.0) * 0.35;
        self.acquire_t = 0.0;
    }

    pub fn reset_stage_fade(&mut self) {
        self.stage_fade_t = 0.0;
    }

    pub fn stage_opacity(&self) -> f32 {
        let t = self.stage_fade_t.clamp(0.0, 1.0);
        let inv = 1.0 - t;
        1.0 - inv * inv * inv
    }

    pub fn trigger_media_fuzz(&mut self) {
        if self.has_real_live_frame {
            self.media_fuzz_t = 1.0;
            self.media_fuzz_pending_front = false;
            return;
        }
        if self.yaw.to_degrees().abs() > 22.0 || self.view_mode != 0 {
            self.media_fuzz_pending_front = true;
        } else {
            self.media_fuzz_t = 0.0;
            self.media_fuzz_pending_front = false;
        }
    }

    #[allow(dead_code)]
    pub fn set_real_live_frame_ready(&mut self, ready: bool) {
        self.has_real_live_frame = ready;
        if ready {
            self.media_fuzz_t = 1.0;
            self.media_fuzz_pending_front = false;
        }
    }

    pub fn activate_snake(&mut self) {
        if self.snake_boot_active || self.snake.active {
            return;
        }
        self.power_on = true;
        self.video_active = false;
        self.view_mode = 0;
        self.side_anim_active = false;
        self.bsod_t = 1.0;
        self.soft_reset_t = 1.0;
        self.slap_t = 1.0;
        self.snake_slap_eject_pending = false;
        self.joy_fall_active = false;
        self.joy_fall_t = 1.0;
        self.phantom_eject_t = 1.0;
        self.snake_boot_active = true;
        self.snake_boot_t = 0.0;
        self.snake_boot_play_triggered = false;
        self.snake_boot_flash_triggered = false;
        self.phantom_tape_loaded = true;
        self.takeover_fuzz_t = 1.0;
        self.joy_spawn_t = 0.0;
        self.joy_pos = Vec3::new(0.0, -0.82, 0.90);
        self.joy_vel = Vec3::new(0.0, 0.0, 0.0);
        self.joy_rot = Vec3::new(0.0, 0.0, 0.0);
        self.joy_ang_vel = Vec3::new(0.0, 0.0, 0.0);
        self.stick_tilt_x = 0.0;
        self.stick_tilt_y = 0.0;
        self.btn_a_press = 0.0;
        self.btn_b_press = 0.0;
        self.snake_boost_t = 0.0;
        self.target_zoom = Self::SNAKE_ZOOM;
    }

    pub fn snake_input(&mut self, cmd: &str) {
        if !self.snake.active || self.joy_fall_active {
            return;
        }
        match cmd {
            "up" => {
                self.stick_tilt_y = -1.0;
                self.stick_tilt_x *= 0.2;
            }
            "down" => {
                self.stick_tilt_y = 1.0;
                self.stick_tilt_x *= 0.2;
            }
            "left" => {
                self.stick_tilt_x = -1.0;
                self.stick_tilt_y *= 0.2;
            }
            "right" => {
                self.stick_tilt_x = 1.0;
                self.stick_tilt_y *= 0.2;
            }
            "a" => self.btn_a_press = 1.0,
            "b" => self.btn_b_press = 1.0,
            _ => {}
        }

        if self.snake.rebinding_slot.is_some() {
            if cmd == "b" {
                self.snake.rebinding_slot = None;
            }
            return;
        }

        match self.snake.screen {
            SnakeScreen::MainMenu => match cmd {
                "up" | "down" => {
                    self.snake.menu_cursor = (self.snake.menu_cursor + 1) % 2;
                }
                "a" => {
                    if self.snake.menu_cursor == 0 {
                        let seed = ((self.phosphor_phase * 100000.0) as u32)
                            ^ self.snake.high_score.wrapping_mul(31)
                            ^ 0x5A17_9C31;
                        self.snake.start_round(seed);
                    } else {
                        self.snake.screen = SnakeScreen::Options;
                        self.snake.options_cursor = 0;
                        self.snake.rebinding_slot = None;
                    }
                }
                _ => {}
            },
            SnakeScreen::Options => match cmd {
                "up" => {
                    self.snake.options_cursor = (self.snake.options_cursor + 7) % 8;
                }
                "down" => {
                    self.snake.options_cursor = (self.snake.options_cursor + 1) % 8;
                }
                "left" => match self.snake.options_cursor {
                    0 => self.snake.wall_wrap = !self.snake.wall_wrap,
                    1 => self.snake.cycle_fruit_count(-1),
                    _ => {}
                },
                "right" => match self.snake.options_cursor {
                    0 => self.snake.wall_wrap = !self.snake.wall_wrap,
                    1 => self.snake.cycle_fruit_count(1),
                    _ => {}
                },
                "a" => match self.snake.options_cursor {
                    0 => self.snake.wall_wrap = !self.snake.wall_wrap,
                    1 => self.snake.cycle_fruit_count(1),
                    c @ 2..=5 => {
                        self.snake.rebinding_slot = Some(c - 2);
                    }
                    6 => self.snake.reset_keybinds(),
                    _ => {
                        self.snake.screen = SnakeScreen::MainMenu;
                        self.snake.rebinding_slot = None;
                    }
                },
                "b" => {
                    self.snake.screen = SnakeScreen::MainMenu;
                    self.snake.rebinding_slot = None;
                }
                _ => {}
            },
            SnakeScreen::Playing => match cmd {
                "up" => self.snake.queue_dir((0, -1)),
                "down" => self.snake.queue_dir((0, 1)),
                "left" => self.snake.queue_dir((-1, 0)),
                "right" => self.snake.queue_dir((1, 0)),
                "a" => {
                    if self.snake.game_over {
                        let seed = ((self.phosphor_phase * 100000.0) as u32)
                            ^ self.snake.high_score.wrapping_mul(31)
                            ^ 0x5A17_9C31;
                        self.snake.start_round(seed);
                    } else if self.snake.paused {
                        self.snake.paused = false;
                    } else {
                        self.snake_boost_t = 0.24;
                    }
                }
                "b" => {
                    if self.snake.game_over || self.snake.paused {
                        self.snake.game_over = false;
                        self.snake.paused = false;
                        self.snake.screen = SnakeScreen::MainMenu;
                    } else {
                        self.snake.paused = true;
                    }
                }
                _ => {}
            },
        }
    }

    pub fn snake_key_event(&mut self, raw_token: &str) -> bool {
        if !self.snake.active || self.joy_fall_active {
            return false;
        }
        if let Some(slot) = self.snake.rebinding_slot {
            self.snake.bind_key(slot, raw_token);
            self.btn_a_press = 0.7;
            return true;
        }
        if let Some(cmd) = self.snake.resolve_key_action(raw_token) {
            self.snake_input(cmd);
            return true;
        }
        false
    }

    pub fn lock_status_code(&self) -> &'static str {
        match self.live_lock_mode.as_str() {
            "soft" => "SOFT",
            "force" => "FORC",
            _ => "LOCK",
        }
    }

    pub fn set_live_lock_mode(&mut self, mode: &str) {
        let norm = match mode.trim().to_ascii_lowercase().as_str() {
            "hard" => "hard",
            "soft" => "soft",
            "force" => "force",
            _ => "standby",
        };
        if self.live_lock_mode != norm {
            self.live_lock_mode = norm.to_string();
        }
        if !self.power_on {
            self.status_code = "OFF";
        } else if self.live_paused {
            self.status_code = "HOLD";
        } else if self.live_streaming || self.cd_tray_open {
            self.status_code = self.lock_status_code();
        } else if self.live_dcd_armed {
            self.status_code = match self.live_lock_mode.as_str() {
                "soft" => "SOFT",
                "force" => "FORC",
                _ => "DCD",
            };
        }
    }

    pub fn sync_signal(&mut self, streaming: bool, dcd_armed: bool, paused: bool, trigger_acquire: bool) {
        let prev_streaming = self.live_streaming;
        self.live_streaming = streaming;
        self.live_dcd_armed = dcd_armed;
        self.live_paused = paused;
        self.status_code = if !self.power_on {
            "OFF"
        } else if paused {
            "HOLD"
        } else if streaming {
            self.lock_status_code()
        } else if dcd_armed {
            match self.live_lock_mode.as_str() {
                "soft" => "SOFT",
                "force" => "FORC",
                _ => "DCD",
            }
        } else {
            "STBY"
        };
        if trigger_acquire {
            self.trigger_acquire();
        }
        if streaming != prev_streaming {
            self.trigger_media_fuzz();
        }
    }

    pub fn trigger_soft_reset(&mut self) {
        self.btn_ripples[2] = 0.0;
        self.soft_reset_t = 0.0;
        self.soft_reset_typed = false;
        self.slap_t = 1.0;
        self.bsod_t = 1.0;
        self.bsod_typed_reset = true;
        self.sync_tear = 0.65;
        self.slot_open = false;
        self.cd_tray_open = false;
        self.knob1_norm = 0.0;
        self.knob2_norm = 0.5;
        self.knob3_norm = 0.5;
        self.knob4_norm = 0.5;
        self.live_streaming = false;
        self.live_dcd_armed = false;
        self.live_lock_mode = "standby".to_string();
        self.live_paused = false;
        self.video_active = false;
        self.has_real_live_frame = false;
        self.buf_ms = 0;
        self.status_code = "STBY";
        self.acquire_t = 1.0;
    }

    pub fn trigger_reset(&mut self) {
        let was_snake = self.snake.active || self.snake_boot_active || self.phantom_tape_loaded;
        self.slap_t = 0.0;
        self.slap_typed_reset = false;
        self.snake_slap_eject_pending = was_snake;
        self.takeover_fuzz_t = 1.0;
        self.soft_reset_t = 1.0;
        self.soft_reset_typed = true;
        self.bsod_t = 1.0;
        self.bsod_typed_reset = true;
        self.sync_tear = 0.0;
        self.slap_roll_counter = self.slap_roll_counter.wrapping_add(1);
        let mut x = self.slap_roll_counter.wrapping_mul(747796405)
            ^ ((self.phosphor_phase * 100000.0) as u32).wrapping_mul(2891336453)
            ^ 0x9E3779B9;
        x ^= x >> 16;
        x = x.wrapping_mul(0x85EBCA6B);
        x ^= x >> 13;
        self.slap_triggers_bsod = self.always_bluescreen || (x % 100) < 3;
        self.slot_open = false;
        self.cd_tray_open = false;
        self.knob1_norm = 0.0;
        self.knob2_norm = 0.5;
        self.knob3_norm = 0.5;
        self.knob4_norm = 0.5;
        self.live_streaming = false;
        self.live_dcd_armed = false;
        self.live_lock_mode = "standby".to_string();
        self.live_paused = false;
        self.video_active = false;
        self.has_real_live_frame = false;
        self.buf_ms = 0;
        self.status_code = "STBY";
        self.acquire_t = 1.0;
    }

    pub fn trigger_universal_eject(&mut self) {
        let was_active = self.live_streaming || self.video_active;
        if self.phantom_tape_loaded || self.snake_boot_active {
            self.snake_boot_active = false;
            self.phantom_tape_loaded = false;
            self.phantom_eject_t = 1.0;
            self.takeover_fuzz_t = 1.0;
        }
        self.live_streaming = false;
        self.live_dcd_armed = false;
        self.live_lock_mode = "standby".to_string();
        self.live_paused = false;
        self.video_active = false;
        self.has_real_live_frame = false;
        self.buf_ms = 0;
        self.acquire_t = 1.0;
        self.status_code = "STBY";
        self.sync_tear = 0.85;
        if was_active {
            self.trigger_media_fuzz();
        }
        if self.is_cd {
            self.cd_tray_open = true;
            self.slot_open = false;
        } else {
            self.slot_open = true;
            self.cd_tray_open = false;
        }
    }

    fn terminal_lines(&self) -> Option<(String, String, String)> {
        if !self.power_on {
            return None;
        }
        let perf_paused = self.performance_mode && self.yaw.to_degrees().abs() > 20.0;
        let acquiring = self.acquire_t < 1.0;
        let hdr = if self.is_cd {
            "> CD-DA OPTICAL MONITOR [44.1 KHZ]"
        } else {
            "> NBSC+ ANALOG MONITOR [N2 CRC-16]"
        };
        if perf_paused {
            Some((
                "> PERF MODE: SIDE VIEW CUTOFF".to_string(),
                "> STATUS: SIGNAL PAUSED".to_string(),
                "> ACTION: RETURN TO FRONT VIEW".to_string(),
            ))
        } else if self.snake_boot_active {
            if self.snake_boot_t < 0.66 {
                Some((
                    "> TAPE TRANSPORT: DECK TAKEOVER".to_string(),
                    "> LOADING PHANTOM CASSETTE...".to_string(),
                    "> AUX JOYSTICK PORT: STANDBY".to_string(),
                ))
            } else {
                Some((
                    "> PHANTOM CASSETTE: ENGAGED".to_string(),
                    "> VECTOR SNAKE CARRIER: ARMED".to_string(),
                    "> INITIALIZING ARCADE CRT...".to_string(),
                ))
            }
        } else if acquiring {
            Some((
                "> ACQUIRING CARRIER LOCK...".to_string(),
                format!("> SYNC BUFFER: {} MS", self.buf_ms.clamp(0, 999)),
                "> PHASE: H-SYNC SWEEP".to_string(),
            ))
        } else if self.live_streaming || self.live_dcd_armed {
            if self.live_paused {
                Some((
                    hdr.to_string(),
                    "> STATUS: FRAME HELD [PAUSED]".to_string(),
                    "> ACTION: RESUME OR RESET".to_string(),
                ))
            } else if self.is_cd {
                Some((
                    hdr.to_string(),
                    "> STATUS: OPTICAL STREAM LIVE".to_string(),
                    format!("> BUFFER: {} MS / LOCKED", self.buf_ms.clamp(0, 999)),
                ))
            } else if self.live_lock_mode == "force" {
                Some((
                    hdr.to_string(),
                    "> STATUS: FORCE MONITOR [~10 FPS]".to_string(),
                    "> MODE: NOISY SYNC FREEWHEEL".to_string(),
                ))
            } else if self.live_lock_mode == "soft" {
                Some((
                    hdr.to_string(),
                    "> STATUS: SOFT LOCK [FREEWHEEL]".to_string(),
                    format!("> BUFFER: {} MS / TRACKING", self.buf_ms.clamp(0, 999)),
                ))
            } else {
                Some((
                    hdr.to_string(),
                    "> STATUS: CARRIER LOCKED LIVE".to_string(),
                    format!("> BUFFER: {} MS / ACTIVE", self.buf_ms.clamp(0, 999)),
                ))
            }
        } else if self.is_cd {
            Some((
                hdr.to_string(),
                "> STATUS: NO DISC MOUNTED".to_string(),
                "> ACTION: LOAD DISC OR ARM DCD".to_string(),
            ))
        } else {
            Some((
                hdr.to_string(),
                "> STATUS: NO VERIFIED SIGNAL".to_string(),
                "> ACTION: ARM DCD OR STREAM WAV".to_string(),
            ))
        }
    }

    pub fn step(&mut self, dt: f32) {
        let dt_c = dt.clamp(0.001, 0.05);

        let shelf_pan_y = if self.shelf_tier == 1 {
            Self::SHELF_TIER2_PAN_Y
        } else {
            0.0
        };
        let shelf_zoom = if self.shelf_tier == 1 { 1.18 } else { Self::HERO_ZOOM };

        if self.reduced_motion {
            self.stage_fade_t = 1.0;
        } else if self.stage_fade_t < 1.0 {
            self.stage_fade_t = (self.stage_fade_t + dt_c / 0.40).min(1.0);
        }

        if self.has_real_live_frame {
            self.media_fuzz_t = 1.0;
            self.media_fuzz_pending_front = false;
        } else {
            if self.media_fuzz_pending_front && self.view_mode == 0 && self.yaw.to_degrees().abs() <= 22.0 {
                self.media_fuzz_pending_front = false;
                self.media_fuzz_t = 0.0;
            }
            if self.media_fuzz_t < 1.0 {
                self.media_fuzz_t = (self.media_fuzz_t + dt_c / 0.14).min(1.0);
            }
        }

        if self.side_anim_active {
            if self.reduced_motion {
                self.side_anim_t = 1.0;
            } else {
                self.side_anim_t = (self.side_anim_t + dt_c / 0.75).min(1.0);
            }
            let t = self.side_anim_t;
            let ease = t * t * (3.0 - 2.0 * t);
            let (goal_yaw, goal_pitch, goal_pan_x, goal_pan_y, goal_zoom) = match self.view_mode {
                -1 => (Self::LEFT_YAW, Self::LEFT_PITCH, Self::LEFT_PAN_X, Self::LEFT_PAN_Y, Self::LEFT_ZOOM),
                1 => (Self::SIDE_YAW, Self::HERO_PITCH, 0.0, 0.0, Self::HERO_ZOOM),
                2 => (Self::SHELF_YAW, Self::SHELF_PITCH, 0.0, shelf_pan_y, shelf_zoom),
                _ => if self.snake.active || self.snake_boot_active || self.joy_fall_active {
                    (Self::HERO_YAW, Self::SNAKE_PITCH, 0.0, Self::SNAKE_PAN_Y, Self::SNAKE_ZOOM)
                } else {
                    (Self::HERO_YAW, Self::HERO_PITCH, 0.0, 0.0, Self::HERO_ZOOM)
                },
            };
            self.yaw = self.side_from_yaw + (goal_yaw - self.side_from_yaw) * ease;
            self.pitch = self.side_from_pitch + (goal_pitch - self.side_from_pitch) * ease;
            self.cam_pan_x = self.side_from_pan_x + (goal_pan_x - self.side_from_pan_x) * ease;
            self.cam_pan_y = self.side_from_pan_y + (goal_pan_y - self.side_from_pan_y) * ease;
            self.zoom = self.side_from_zoom + (goal_zoom - self.side_from_zoom) * ease;
            self.target_yaw = self.yaw;
            self.target_pitch = self.pitch;
            self.target_zoom = self.zoom;
            if self.side_anim_t >= 1.0 {
                self.side_anim_active = false;
            }
        } else {
            if !self.dragging {
                let (rest_yaw, rest_pitch, rest_pan_x, rest_pan_y) = match self.view_mode {
                    -1 => (Self::LEFT_YAW, Self::LEFT_PITCH, Self::LEFT_PAN_X, Self::LEFT_PAN_Y),
                    1 => (Self::SIDE_YAW, Self::HERO_PITCH, 0.0, 0.0),
                    2 => (Self::SHELF_YAW, Self::SHELF_PITCH, 0.0, shelf_pan_y),
                    _ => if self.snake.active || self.snake_boot_active || self.joy_fall_active {
                        (Self::HERO_YAW, Self::SNAKE_PITCH, 0.0, Self::SNAKE_PAN_Y)
                    } else {
                        (Self::HERO_YAW, Self::HERO_PITCH, 0.0, 0.0)
                    },
                };
                self.target_yaw += (rest_yaw - self.target_yaw) * (2.2 * dt_c).min(1.0);
                self.target_pitch += (rest_pitch - self.target_pitch) * (2.2 * dt_c).min(1.0);
                self.cam_pan_x += (rest_pan_x - self.cam_pan_x) * (3.2 * dt_c).min(1.0);
                self.cam_pan_y += (rest_pan_y - self.cam_pan_y) * (3.2 * dt_c).min(1.0);
            }
            self.vel_yaw = (self.vel_yaw + (self.target_yaw - self.yaw) * 9.5 * dt_c) * 0.84;
            self.vel_pitch = (self.vel_pitch + (self.target_pitch - self.pitch) * 9.5 * dt_c) * 0.84;
            if self.view_mode == 2 {
                self.yaw = (self.yaw + self.vel_yaw).clamp(Self::SHELF_YAW - 0.55, Self::SHELF_YAW + 0.55);
            } else {
                self.yaw = (self.yaw + self.vel_yaw).clamp(-1.50, 1.52);
            }
            self.pitch = (self.pitch + self.vel_pitch).clamp(-0.70, 0.76);
            self.zoom += (self.target_zoom - self.zoom) * (10.0 * dt_c).min(1.0);
        }

        for (i, slide) in self.shelf_slides.iter_mut().enumerate() {
            let target = if self.shelf_selected == Some(i) { 1.0 } else { 0.0 };
            *slide += (target - *slide) * (9.0 * dt_c).min(1.0);
        }

        let sig = match self.terminal_lines() {
            Some((a, b, c)) => format!("{}|{}|{}", a, b, c),
            None => String::new(),
        };
        if sig != self.last_term_sig {
            self.last_term_sig = sig;
            self.term_type_elapsed = 0.0;
        } else if self.power_on {
            self.term_type_elapsed = (self.term_type_elapsed + dt_c).min(10.0);
        }

        if self.snake_boot_active && !self.snake_slap_eject_pending {
            self.snake_boot_t = (self.snake_boot_t + dt_c / 1.15).min(1.0);
            if self.snake_boot_t >= 0.66 && !self.snake_boot_play_triggered {
                self.snake_boot_play_triggered = true;
                self.btn_ripples[3] = 0.0;
            }
            if self.snake_boot_t >= 0.78 && !self.snake_boot_flash_triggered {
                self.snake_boot_flash_triggered = true;
                self.takeover_fuzz_t = 0.0;
                self.joy_spawn_t = 0.0;
            }
            if self.snake_boot_t >= 1.0 {
                self.snake_boot_active = false;
                let seed = ((self.phosphor_phase * 100000.0) as u32) ^ 0x5A17_9C31;
                self.snake.open_menu(seed);
            }
        }
        if self.takeover_fuzz_t < 1.0 {
            self.takeover_fuzz_t = (self.takeover_fuzz_t + dt_c / 0.24).min(1.0);
        }
        if self.phantom_eject_t < 1.0 {
            self.phantom_eject_t = (self.phantom_eject_t + dt_c / 0.44).min(1.0);
        }

        // Physical active-media visual cues on the left-hand shoebox deck:
        // Phantom takeover / eject overrides deck lid briefly; otherwise CD/Tape cues apply.
        let (target_flap, target_cart, target_cd, flap_open_fast) = if self.snake_boot_active {
            if self.snake_boot_t < 0.42 {
                (52.0, 0.0, 0.0, true)
            } else {
                (0.0, 0.0, 0.0, true)
            }
        } else if self.phantom_eject_t < 0.50 {
            (46.0, 0.0, 0.0, true)
        } else if self.phantom_tape_loaded {
            (0.0, 0.0, 0.0, false)
        } else if self.is_cd {
            (0.0, 0.0, if self.cd_tray_open { 1.0 } else { 0.44 }, false)
        } else {
            (
                if self.slot_open { 40.0 } else { 18.0 },
                if self.slot_open { 1.0 } else { 0.35 },
                0.0,
                false,
            )
        };
        let flap_rate = if flap_open_fast {
            if target_flap > self.flap_angle_deg { 16.0 } else { 15.0 }
        } else if target_flap > self.flap_angle_deg {
            10.0
        } else {
            7.5
        };
        self.flap_angle_deg += (target_flap - self.flap_angle_deg) * (flap_rate * dt_c).min(1.0);
        let cart_rate = if target_cart > self.cartridge_insert { 7.5 } else { 11.0 };
        self.cartridge_insert += (target_cart - self.cartridge_insert) * (cart_rate * dt_c).min(1.0);
        self.cd_tray_slide += (target_cd - self.cd_tray_slide) * (8.5 * dt_c).min(1.0);
        if self.acquire_t < 1.0 {
            self.acquire_t = (self.acquire_t + dt_c / self.acquire_dur.max(0.18)).min(1.0);
        }

        self.power_press *= (1.0 - 7.0 * dt_c).max(0.0);
        self.power_pulse = (self.power_pulse - 1.8 * dt_c).max(0.0);

        for r in &mut self.btn_ripples {
            if *r < 1.0 {
                *r = (*r + dt_c / 0.22).min(1.0);
            }
        }

        if self.soft_reset_t < 1.0 {
            self.soft_reset_t = (self.soft_reset_t + dt_c / 0.36).min(1.0);
            if !self.soft_reset_typed && self.soft_reset_t >= 0.45 {
                self.soft_reset_typed = true;
                self.term_type_elapsed = 0.0;
            }
        }

        if self.slap_t < 1.0 {
            self.slap_t = (self.slap_t + dt_c / 1.25).min(1.0);
            if self.snake_slap_eject_pending && self.slap_t >= 0.28 {
                let had_joystick = self.snake.active || (self.snake_boot_active && self.snake_boot_flash_triggered);
                self.snake_slap_eject_pending = false;
                self.snake_boot_active = false;
                self.snake.active = false;
                self.snake.rebinding_slot = None;
                self.phantom_tape_loaded = false;
                self.phantom_eject_t = 0.0;
                if had_joystick {
                    self.joy_fall_active = true;
                    self.joy_fall_t = 0.0;
                    self.joy_pos = Vec3::new(0.0, -0.82, 0.90);
                    self.joy_vel = Vec3::new(4.35, 1.85, 0.32);
                    self.joy_rot = Vec3::new(0.0, 0.0, 0.0);
                    self.joy_ang_vel = Vec3::new(8.5, 4.2, -13.5);

                    self.throw_roll_counter = self.throw_roll_counter.wrapping_add(1);
                    let mut s = self.throw_roll_counter.wrapping_mul(1103515245)
                        ^ ((self.phosphor_phase * 100000.0) as u32).wrapping_mul(2654435761)
                        ^ self.snake.score.wrapping_mul(2246822519)
                        ^ 0xA341_316C;
                    s ^= s >> 16;
                    s = s.wrapping_mul(0x85EBCA6B);
                    s ^= s >> 13;
                    if !self.reduced_motion && (s % 100) < 5 {
                        self.env_shake_t = 0.0;
                        self.env_shake_seed = s.max(1);
                    }
                } else {
                    self.target_zoom = Self::HERO_ZOOM;
                }
            }
            if self.slap_triggers_bsod && self.slap_t >= 0.28 && self.bsod_t >= 1.0 && !self.slap_typed_reset {
                self.bsod_t = 0.0;
                self.bsod_typed_reset = false;
                self.slap_typed_reset = true;
            } else if !self.slap_triggers_bsod && !self.slap_typed_reset && self.slap_t >= 0.78 {
                self.slap_typed_reset = true;
                self.term_type_elapsed = 0.0;
            }
        }

        if (self.snake.active || (self.snake_boot_active && self.snake_boot_flash_triggered)) && !self.joy_fall_active {
            if self.joy_spawn_t < 1.0 {
                self.joy_spawn_t = (self.joy_spawn_t + dt_c / 0.30).min(1.0);
            }
        }

        if self.snake.active && !self.joy_fall_active {
            self.stick_tilt_x *= (1.0 - 5.5 * dt_c).max(0.0);
            self.stick_tilt_y *= (1.0 - 5.5 * dt_c).max(0.0);
            self.btn_a_press = (self.btn_a_press - 4.8 * dt_c).max(0.0);
            self.btn_b_press = (self.btn_b_press - 4.8 * dt_c).max(0.0);
            self.snake_boost_t = (self.snake_boost_t - dt_c).max(0.0);
            if self.power_on && self.view_mode == 0 && self.slap_t >= 1.0 {
                self.snake.tick(dt_c, self.snake_boost_t > 0.0);
            }
        }

        if self.joy_fall_active {
            self.joy_fall_t = (self.joy_fall_t + dt_c / 0.72).min(1.0);
            self.joy_vel.y -= 5.4 * dt_c;
            self.joy_pos.x += self.joy_vel.x * dt_c;
            self.joy_pos.y += self.joy_vel.y * dt_c;
            self.joy_pos.z += self.joy_vel.z * dt_c;
            self.joy_rot.x += self.joy_ang_vel.x * dt_c;
            self.joy_rot.y += self.joy_ang_vel.y * dt_c;
            self.joy_rot.z += self.joy_ang_vel.z * dt_c;
            if self.joy_fall_t >= 1.0 || self.joy_pos.x > 2.85 || self.joy_pos.y < -2.6 {
                self.joy_fall_active = false;
                self.target_zoom = Self::HERO_ZOOM;
            }
        }

        if self.reduced_motion {
            self.env_shake_t = 1.0;
            self.sync_tear = 0.0;
        } else {
            if self.env_shake_t < 1.0 {
                self.env_shake_t = (self.env_shake_t + dt_c / 0.36).min(1.0);
            }
            self.sync_tear = (self.sync_tear - 1.8 * dt_c).max(0.0);
        }

        if self.bsod_t < 1.0 {
            self.bsod_t = (self.bsod_t + dt_c / 3.6).min(1.0);
            if !self.bsod_typed_reset && self.bsod_t >= 1.0 {
                self.bsod_typed_reset = true;
                self.term_type_elapsed = 0.0;
            }
        }

        if !self.reduced_motion || self.snake.active {
            self.phosphor_phase = (self.phosphor_phase + dt_c / 12.0) % 1.0;
        }
    }

    fn rotate_pt(&self, p: Vec3) -> Vec3 {
        let cy = self.yaw.cos();
        let sy = self.yaw.sin();
        let cp = self.pitch.cos();
        let sp = self.pitch.sin();
        let px = p.x - self.cam_pan_x;
        let py = p.y - self.cam_pan_y;

        let x1 = px * cy - p.z * sy;
        let z1 = px * sy + p.z * cy;
        let y2 = py * cp - z1 * sp;
        let z2 = py * sp + z1 * cp;
        Vec3::new(x1, y2, z2)
    }

    fn to_cam(&self, p: Vec3) -> (f32, f32, f32) {
        let r = self.rotate_pt(p);
        (r.x, r.y, Self::CAM_DIST - r.z)
    }

    fn env_shake_offset(&self) -> (f32, f32, f32) {
        if self.env_shake_t >= 1.0 {
            return (0.0, 0.0, 0.0);
        }
        let t = self.env_shake_t.clamp(0.0, 1.0);
        let decay = 1.0 - t;
        let env = decay * decay;
        let pb = (self.env_shake_seed & 0xFF) as f32 * 0.13;
        let sx = ((t * 58.0 + pb).sin() * 0.65 + (t * 97.0 + pb * 1.7).cos() * 0.35) * 14.0 * env;
        let sy = ((t * 67.0 + pb * 1.3).cos() * 0.65 + (t * 113.0 + pb * 0.7).sin() * 0.35) * 11.0 * env;
        let roll = (t * 43.0 + pb * 2.1).sin() * 0.022 * env;
        (sx, sy, roll)
    }

    fn project_cam(&self, cx: f32, cy: f32, cz: f32, view_w: f32, view_h: f32) -> (f32, f32) {
        let tan_half_fov = (Self::FOV_DEG * 0.5).to_radians().tan();
        let focal = (view_h.min(view_w * 0.72) * 0.52) / tan_half_fov * self.zoom;
        let z_safe = cz.max(Self::NEAR_PLANE);
        let dx = cx * (focal / z_safe);
        let dy = -cy * (focal / z_safe);
        let (sh_x, sh_y, sh_roll) = self.env_shake_offset();
        if sh_roll != 0.0 || sh_x != 0.0 || sh_y != 0.0 {
            let (sr, cr) = sh_roll.sin_cos();
            let rx = dx * cr - dy * sr;
            let ry = dx * sr + dy * cr;
            (view_w * 0.5 + rx + sh_x, view_h * 0.50 + ry + sh_y)
        } else {
            (view_w * 0.5 + dx, view_h * 0.50 + dy)
        }
    }

    fn project(&self, p: Vec3, view_w: f32, view_h: f32) -> (f32, f32, f32) {
        let (cx, cy, cz) = self.to_cam(p);
        let (sx, sy) = self.project_cam(cx, cy, cz, view_w, view_h);
        (sx, sy, Self::CAM_DIST - cz)
    }

    fn push_seg(&self, buf: &mut String, a: Vec3, b: Vec3, view_w: f32, view_h: f32) {
        let (mut ax, mut ay, mut az) = self.to_cam(a);
        let (mut bx, mut by, mut bz) = self.to_cam(b);

        if (az < Self::NEAR_PLANE && bz < Self::NEAR_PLANE)
            || (az > Self::FAR_PLANE && bz > Self::FAR_PLANE)
        {
            return;
        }
        if az < Self::NEAR_PLANE {
            let t = (Self::NEAR_PLANE - az) / (bz - az);
            ax += (bx - ax) * t;
            ay += (by - ay) * t;
            az = Self::NEAR_PLANE;
        } else if bz < Self::NEAR_PLANE {
            let t = (Self::NEAR_PLANE - bz) / (az - bz);
            bx += (ax - bx) * t;
            by += (ay - by) * t;
            bz = Self::NEAR_PLANE;
        }
        if az > Self::FAR_PLANE {
            let t = (Self::FAR_PLANE - az) / (bz - az);
            ax += (bx - ax) * t;
            ay += (by - ay) * t;
            az = Self::FAR_PLANE;
        } else if bz > Self::FAR_PLANE {
            let t = (Self::FAR_PLANE - bz) / (az - bz);
            bx += (ax - bx) * t;
            by += (ay - by) * t;
            bz = Self::FAR_PLANE;
        }

        let (sax, say) = self.project_cam(ax, ay, az, view_w, view_h);
        let (sbx, sby) = self.project_cam(bx, by, bz, view_w, view_h);
        let _ = write!(buf, "M {:.1} {:.1} L {:.1} {:.1} ", sax, say, sbx, sby);
    }

    fn push_loop(&self, buf: &mut String, pts: &[Vec3], view_w: f32, view_h: f32) {
        if pts.len() < 2 {
            return;
        }
        for i in 0..pts.len() {
            let next = (i + 1) % pts.len();
            self.push_seg(buf, pts[i], pts[next], view_w, view_h);
        }
    }

    fn camera_world_pos(&self) -> Vec3 {
        let cy = self.yaw.cos();
        let sy = self.yaw.sin();
        let cp = self.pitch.cos();
        let sp = self.pitch.sin();
        let py = Self::CAM_DIST * sp;
        let z1 = Self::CAM_DIST * cp;
        Vec3::new(
            z1 * sy + self.cam_pan_x,
            py + self.cam_pan_y,
            z1 * cy,
        )
    }

    fn ray_hits_aabb(cam: Vec3, p: Vec3, bmin: Vec3, bmax: Vec3) -> bool {
        let d = Vec3::new(p.x - cam.x, p.y - cam.y, p.z - cam.z);
        let mut tmin = 0.0_f32;
        let mut tmax = 0.994_f32;
        for (o, dir, lo, hi) in [
            (cam.x, d.x, bmin.x, bmax.x),
            (cam.y, d.y, bmin.y, bmax.y),
            (cam.z, d.z, bmin.z, bmax.z),
        ] {
            if dir.abs() < 1e-6 {
                if o <= lo || o >= hi {
                    return false;
                }
            } else {
                let inv = 1.0 / dir;
                let mut t0 = (lo - o) * inv;
                let mut t1 = (hi - o) * inv;
                if t0 > t1 {
                    std::mem::swap(&mut t0, &mut t1);
                }
                tmin = tmin.max(t0);
                tmax = tmax.min(t1);
                if tmin >= tmax {
                    return false;
                }
            }
        }
        true
    }

    fn ray_hits_shroud(cam: Vec3, p: Vec3) -> bool {
        let d = Vec3::new(p.x - cam.x, p.y - cam.y, p.z - cam.z);
        let mut tmin = 0.0_f32;
        let mut tmax = 0.994_f32;
        let sx = 0.28_f32 / 0.42_f32;
        let sy_t = 0.24_f32 / 0.42_f32;
        let sy_b = 0.26_f32 / 0.42_f32;
        let planes = [
            (0.0_f32, 0.0_f32, 1.0_f32, -0.522_f32),
            (0.0, 0.0, -1.0, 0.938),
            (1.0, 0.0, -sx, 0.608 + sx * 0.94),
            (-1.0, 0.0, -sx, 0.608 + sx * 0.94),
            (0.0, 1.0, -sy_t, 0.618 + sy_t * 0.94),
            (0.0, -1.0, -sy_b, 0.558 + sy_b * 0.94),
        ];
        for (a, b, c, rhs) in planes {
            let num = rhs - (a * cam.x + b * cam.y + c * cam.z);
            let den = a * d.x + b * d.y + c * d.z;
            if den.abs() < 1e-6 {
                if num < 0.0 {
                    return false;
                }
            } else {
                let t = num / den;
                if den > 0.0 {
                    tmax = tmax.min(t);
                } else {
                    tmin = tmin.max(t);
                }
                if tmin >= tmax {
                    return false;
                }
            }
        }
        true
    }

    fn point_occluded_by_crt(cam: Vec3, p: Vec3) -> bool {
        Self::ray_hits_aabb(
            cam,
            p,
            Vec3::new(-0.888, -0.818, -0.518),
            Vec3::new(0.888, 0.858, 0.578),
        ) || Self::ray_hits_shroud(cam, p)
    }

    fn point_occluded_by_crt_or_deck(cam: Vec3, p: Vec3) -> bool {
        Self::point_occluded_by_crt(cam, p)
            || Self::ray_hits_aabb(
                cam,
                p,
                Vec3::new(-1.648, -0.818, -0.518),
                Vec3::new(-0.888, -0.635, 0.578),
            )
            || Self::ray_hits_aabb(
                cam,
                p,
                Vec3::new(-1.595, -0.635, -0.518),
                Vec3::new(-0.888, -0.582, 0.578),
            )
    }

    fn push_seg_clipped_with<F>(
        &self,
        buf: &mut String,
        a: Vec3,
        b: Vec3,
        is_occluded: F,
        view_w: f32,
        view_h: f32,
    ) where
        F: Fn(Vec3) -> bool,
    {
        let lerp = |t: f32| -> Vec3 {
            Vec3::new(
                a.x + (b.x - a.x) * t,
                a.y + (b.y - a.y) * t,
                a.z + (b.z - a.z) * t,
            )
        };
        let n = 20_usize;
        let mut run_start: Option<f32> = None;
        let mut prev_vis = !is_occluded(a);
        if prev_vis {
            run_start = Some(0.0);
        }

        for i in 1..=n {
            let t1 = i as f32 / n as f32;
            let t0 = (i - 1) as f32 / n as f32;
            let cur_vis = !is_occluded(lerp(t1));
            if cur_vis != prev_vis {
                let mut lo = t0;
                let mut hi = t1;
                for _ in 0..6 {
                    let mid = 0.5 * (lo + hi);
                    let mid_vis = !is_occluded(lerp(mid));
                    if mid_vis == prev_vis {
                        lo = mid;
                    } else {
                        hi = mid;
                    }
                }
                let edge_t = 0.5 * (lo + hi);
                if prev_vis {
                    if let Some(s) = run_start.take() {
                        if edge_t - s > 0.004 {
                            self.push_seg(buf, lerp(s), lerp(edge_t), view_w, view_h);
                        }
                    }
                } else {
                    run_start = Some(edge_t);
                }
                prev_vis = cur_vis;
            }
        }
        if let Some(s) = run_start {
            if 1.0 - s > 0.004 {
                self.push_seg(buf, lerp(s), b, view_w, view_h);
            }
        }
    }

    fn push_seg_clipped_by_crt(&self, buf: &mut String, a: Vec3, b: Vec3, cam: Vec3, view_w: f32, view_h: f32) {
        self.push_seg_clipped_with(buf, a, b, |p| Self::point_occluded_by_crt(cam, p), view_w, view_h);
    }

    fn push_seg_clipped_by_scene(&self, buf: &mut String, a: Vec3, b: Vec3, cam: Vec3, view_w: f32, view_h: f32) {
        self.push_seg_clipped_with(
            buf,
            a,
            b,
            |p| Self::point_occluded_by_crt_or_deck(cam, p),
            view_w,
            view_h,
        );
    }

    fn push_ring_clipped_front_z(
        &self,
        buf: &mut String,
        cx: f32,
        cy: f32,
        cz: f32,
        r: f32,
        steps: usize,
        z_clip: f32,
        cam: Vec3,
        view_w: f32,
        view_h: f32,
    ) {
        for i in 0..steps {
            let a0 = (i as f32 / steps as f32) * 2.0 * PI;
            let a1 = ((i + 1) as f32 / steps as f32) * 2.0 * PI;
            let mut p0 = Vec3::new(cx + a0.cos() * r, cy, cz + a0.sin() * r);
            let mut p1 = Vec3::new(cx + a1.cos() * r, cy, cz + a1.sin() * r);
            if p0.z < z_clip && p1.z < z_clip {
                continue;
            }
            if p0.z < z_clip {
                let t = (z_clip - p0.z) / (p1.z - p0.z);
                p0 = Vec3::new(p0.x + (p1.x - p0.x) * t, cy, z_clip);
            } else if p1.z < z_clip {
                let t = (z_clip - p1.z) / (p0.z - p1.z);
                p1 = Vec3::new(p1.x + (p0.x - p1.x) * t, cy, z_clip);
            }
            self.push_seg_clipped_by_crt(buf, p0, p1, cam, view_w, view_h);
        }
    }

    fn push_loop_clipped_by_crt(&self, buf: &mut String, pts: &[Vec3], cam: Vec3, view_w: f32, view_h: f32) {
        if pts.len() < 2 {
            return;
        }
        for i in 0..pts.len() {
            let next = (i + 1) % pts.len();
            self.push_seg_clipped_by_crt(buf, pts[i], pts[next], cam, view_w, view_h);
        }
    }

    fn eval_face(&self, pts: &[Vec3; 4]) -> Option<(f32, f32)> {
        let r0 = self.rotate_pt(pts[0]);
        let r1 = self.rotate_pt(pts[1]);
        let r2 = self.rotate_pt(pts[2]);
        let r3 = self.rotate_pt(pts[3]);

        let cz_avg = Self::CAM_DIST - 0.25 * (r0.z + r1.z + r2.z + r3.z);
        if cz_avg < Self::NEAR_PLANE || cz_avg > Self::FAR_PLANE {
            return None;
        }

        let e1 = Vec3::new(r1.x - r0.x, r1.y - r0.y, r1.z - r0.z);
        let e2 = Vec3::new(r2.x - r0.x, r2.y - r0.y, r2.z - r0.z);
        let nx = e1.y * e2.z - e1.z * e2.y;
        let ny = e1.z * e2.x - e1.x * e2.z;
        let nz = e1.x * e2.y - e1.y * e2.x;

        let fcx = 0.25 * (r0.x + r1.x + r2.x + r3.x);
        let fcy = 0.25 * (r0.y + r1.y + r2.y + r3.y);
        let fcz = 0.25 * (r0.z + r1.z + r2.z + r3.z);
        let vx = -fcx;
        let vy = -fcy;
        let vz = Self::CAM_DIST - fcz;

        if (nx * vx + ny * vy + nz * vz) <= 0.0 {
            return None;
        }

        let n_len = (nx * nx + ny * ny + nz * nz).sqrt().max(1e-5);
        let ld = self.light_dir;
        let ndotl = ((nx * ld.x + ny * ld.y + nz * ld.z) / n_len).clamp(-1.0, 1.0);
        let avg_z = 0.25 * (r0.z + r1.z + r2.z + r3.z);
        Some((avg_z, ndotl))
    }

    fn project_quad_2d(&self, pts: &[Vec3; 4], view_w: f32, view_h: f32) -> [(f32, f32); 4] {
        let p0 = self.project(pts[0], view_w, view_h);
        let p1 = self.project(pts[1], view_w, view_h);
        let p2 = self.project(pts[2], view_w, view_h);
        let p3 = self.project(pts[3], view_w, view_h);
        [(p0.0, p0.1), (p1.0, p1.1), (p2.0, p2.1), (p3.0, p3.1)]
    }

    fn project_bbox(&self, pts: &[Vec3], view_w: f32, view_h: f32, pad_uv: f32) -> (f32, f32, f32, f32) {
        let mut min_x = f32::INFINITY;
        let mut min_y = f32::INFINITY;
        let mut max_x = f32::NEG_INFINITY;
        let mut max_y = f32::NEG_INFINITY;
        for p in pts {
            let (sx, sy, _) = self.project(*p, view_w, view_h);
            min_x = min_x.min(sx / view_w);
            min_y = min_y.min(sy / view_h);
            max_x = max_x.max(sx / view_w);
            max_y = max_y.max(sy / view_h);
        }
        let x0 = (min_x - pad_uv).clamp(0.0, 1.0);
        let y0 = (min_y - pad_uv).clamp(0.0, 1.0);
        let x1 = (max_x + pad_uv).clamp(0.0, 1.0);
        let y1 = (max_y + pad_uv).clamp(0.0, 1.0);
        (x0, y0, (x1 - x0).max(0.01), (y1 - y0).max(0.01))
    }

    fn push_quad_parallel_shade_with<F>(
        &self,
        buf: &mut String,
        pts: &[Vec3; 4],
        step_override: Option<f32>,
        clip_fn: Option<F>,
        view_w: f32,
        view_h: f32,
    ) where
        F: Fn(Vec3) -> bool,
    {
        let dist = |a: Vec3, b: Vec3| -> f32 {
            let dx = a.x - b.x;
            let dy = a.y - b.y;
            let dz = a.z - b.z;
            (dx * dx + dy * dy + dz * dz).sqrt()
        };
        let w_len = 0.5 * (dist(pts[0], pts[3]) + dist(pts[1], pts[2]));
        let h_len = 0.5 * (dist(pts[0], pts[1]) + dist(pts[3], pts[2]));
        if w_len < 0.012 || h_len < 0.012 {
            return;
        }

        let cfg = self.light_preset.config();
        let mut step = step_override.unwrap_or(cfg.hatch_step);
        if self.performance_mode {
            step *= 1.45;
        }

        let lerp3 = |a: Vec3, b: Vec3, t: f32| -> Vec3 {
            Vec3::new(a.x + (b.x - a.x) * t, a.y + (b.y - a.y) * t, a.z + (b.z - a.z) * t)
        };
        let sample_uv = |u: f32, v: f32| -> Vec3 {
            let uc = u.clamp(0.015, 0.985);
            let vc = v.clamp(0.015, 0.985);
            let top = lerp3(pts[0], pts[3], uc);
            let bot = lerp3(pts[1], pts[2], uc);
            lerp3(top, bot, vc)
        };
        let emit = |buf: &mut String, a: Vec3, b: Vec3| {
            if let Some(ref f) = clip_fn {
                self.push_seg_clipped_with(buf, a, b, f, view_w, view_h);
            } else {
                self.push_seg(buf, a, b, view_w, view_h);
            }
        };

        // Single-direction parallel diagonal line shading (no diamond cross-hatch)
        if cfg.angle_sign >= 0.0 {
            let mut c = 0.5 * step;
            while c < w_len + h_len - 0.006 {
                let s_min = (c - h_len).max(0.0);
                let s_max = c.min(w_len);
                if s_max - s_min > 0.006 {
                    let a = sample_uv(s_min / w_len, (c - s_min) / h_len);
                    let b = sample_uv(s_max / w_len, (c - s_max) / h_len);
                    emit(buf, a, b);
                }
                c += step;
            }
        } else {
            let mut c = -h_len + 0.5 * step;
            while c < w_len - 0.006 {
                let s_min = c.max(0.0);
                let s_max = (c + h_len).min(w_len);
                if s_max - s_min > 0.006 {
                    let a = sample_uv(s_min / w_len, (s_min - c) / h_len);
                    let b = sample_uv(s_max / w_len, (s_max - c) / h_len);
                    emit(buf, a, b);
                }
                c += step;
            }
        }
    }

    fn push_quad_parallel_shade(
        &self,
        buf: &mut String,
        pts: &[Vec3; 4],
        step_override: Option<f32>,
        clip_crt: bool,
        cam_w: Vec3,
        view_w: f32,
        view_h: f32,
    ) {
        if clip_crt {
            self.push_quad_parallel_shade_with(
                buf,
                pts,
                step_override,
                Some(|p| Self::point_occluded_by_crt(cam_w, p)),
                view_w,
                view_h,
            );
        } else {
            self.push_quad_parallel_shade_with(
                buf,
                pts,
                step_override,
                None::<fn(Vec3) -> bool>,
                view_w,
                view_h,
            );
        }
    }

    fn collect_face(
        &self,
        faces: &mut Vec<(f32, u8, [(f32, f32); 4])>,
        pts: [Vec3; 4],
        is_deck: bool,
        view_w: f32,
        view_h: f32,
    ) -> bool {
        let Some((avg_z, ndotl)) = self.eval_face(&pts) else {
            return false;
        };

        let tier = if is_deck {
            3
        } else if ndotl >= 0.50 {
            2
        } else if ndotl >= 0.12 {
            1
        } else {
            0
        };

        let p0 = self.project(pts[0], view_w, view_h);
        let p1 = self.project(pts[1], view_w, view_h);
        let p2 = self.project(pts[2], view_w, view_h);
        let p3 = self.project(pts[3], view_w, view_h);
        faces.push((avg_z, tier, [(p0.0, p0.1), (p1.0, p1.1), (p2.0, p2.1), (p3.0, p3.1)]));
        true
    }

    fn collect_shoebox_face(
        &self,
        faces: &mut Vec<(f32, u8, [(f32, f32); 4])>,
        pts: [Vec3; 4],
        view_w: f32,
        view_h: f32,
    ) -> bool {
        let Some((avg_z, _)) = self.eval_face(&pts) else {
            return false;
        };
        let p0 = self.project(pts[0], view_w, view_h);
        let p1 = self.project(pts[1], view_w, view_h);
        let p2 = self.project(pts[2], view_w, view_h);
        let p3 = self.project(pts[3], view_w, view_h);
        faces.push((avg_z, 4, [(p0.0, p0.1), (p1.0, p1.1), (p2.0, p2.1), (p3.0, p3.1)]));
        true
    }

    pub fn project_svg(&self, view_w: f32, view_h: f32) -> CrtProjectedLayers {
        let mut grid_inner = String::with_capacity(2048);
        let mut grid_outer = String::with_capacity(2048);
        let mut axis_x = String::with_capacity(128);
        let mut axis_y = String::with_capacity(128);
        let mut axis_z = String::with_capacity(128);
        let mut back = String::with_capacity(2048);
        let mut faces_list: Vec<(f32, u8, [(f32, f32); 4])> = Vec::with_capacity(48);
        let mut hatch_lines = String::with_capacity(6144);
        let mut cab = String::with_capacity(4096);
        let mut spec = String::with_capacity(1024);
        let mut screen_backing = String::with_capacity(1024);
        let mut screen_grid = String::with_capacity(2048);
        let mut scr = String::with_capacity(3072);
        let mut ctrl = String::with_capacity(4096);
        let mut knob_caps = String::with_capacity(1024);
        let mut knob_notches = String::with_capacity(256);
        let mut engravings = String::with_capacity(2048);
        let mut accent = String::with_capacity(1024);
        let mut phos = String::with_capacity(512);
        let mut flip_discs = String::with_capacity(4096);
        let mut screen_text = String::with_capacity(4096);
        let mut screen_fx = String::with_capacity(1024);
        let mut screen_err = String::with_capacity(1024);
        let mut btn_ripples = String::with_capacity(1024);
        let mut led_pwr = String::with_capacity(512);
        let mut led_sig = String::with_capacity(512);
        let mut led_dcd = String::with_capacity(512);
        let mut led_pwr_glow = String::with_capacity(256);
        let mut led_sig_glow = String::with_capacity(256);
        let mut led_dcd_glow = String::with_capacity(256);
        let mut crack_edges = String::with_capacity(256);
        let mut bandaid_fill = String::with_capacity(256);
        let mut bandaid_edges = String::with_capacity(512);
        let mut hand_fill = String::with_capacity(4096);
        let mut hand_detail = String::with_capacity(2048);
        let mut hand_wire = String::with_capacity(4096);
        let mut joy_fill = String::with_capacity(1024);
        let mut joy_wire = String::with_capacity(2048);
        let mut joy_accent = String::with_capacity(1024);
        let mut phantom_tape_wire = String::with_capacity(512);
        let mut phantom_tape_detail = String::with_capacity(512);

        // 180° Rear Cassette Shelf ("Mini Albums"): completely unloads/culls the CRT & shoebox while facing the shelf
        if self.yaw.abs() > PI * 0.52 {
            return self.emit_rear_cassette_shelf(view_w, view_h);
        }

        let y_floor = -0.82;
        let cx0 = -0.89;
        let cx1 = 0.89;
        let cy_top = 0.86;
        let cy_bot = y_floor; // -0.82
        let zf = 0.58;
        let zm = 0.20;
        let zb = -0.52;
        let zr = -0.94;
        let zn = -1.26;

        let cam_w = self.camera_world_pos();
        let dx0 = -1.65;
        let dx1 = cx0; // -0.89 flush joint against CRT left wall
        let dy_top = -0.58;
        let dy_bot = y_floor; // -0.82 (height = 0.24)
        let dzf = zf; // 0.58 flush front
        let dzb = zb; // -0.52 flush boxy rear
        let left_y_bot = dy_top;

        let footprint_occluded = |mx: f32, mz: f32| -> bool {
            let in_crt = mx > cx0 + 0.01 && mx < cx1 - 0.01 && mz > zb + 0.01 && mz < zf - 0.01;
            let in_deck = mx > dx0 + 0.01
                && mx < dx1 - 0.01
                && mz > dzb + 0.01
                && mz < dzf - 0.01;
            in_crt || in_deck
        };

        // 0. 20x20 mm Calibrated Ground Grid Bed at y_floor (masked under CRT & Shoebox footprints)
        let mm20 = 20.0 / 180.0;
        let grid_n = 18;
        let r_inner = 1.65;
        let r_outer = 2.35;
        for i in -grid_n..=grid_n {
            let coord = i as f32 * mm20;
            for s in -grid_n..grid_n {
                let c0 = s as f32 * mm20;
                let c1 = (s + 1) as f32 * mm20;
                let cm = 0.5 * (c0 + c1);

                let rz = (coord * coord + cm * cm).sqrt();
                if rz <= r_outer && !footprint_occluded(coord, cm) {
                    let dst = if rz <= r_inner { &mut grid_inner } else { &mut grid_outer };
                    self.push_seg(dst, Vec3::new(coord, y_floor, c0), Vec3::new(coord, y_floor, c1), view_w, view_h);
                }

                let rx_g = (cm * cm + coord * coord).sqrt();
                if rx_g <= r_outer && !footprint_occluded(cm, coord) {
                    let dst = if rx_g <= r_inner { &mut grid_inner } else { &mut grid_outer };
                    self.push_seg(dst, Vec3::new(c0, y_floor, coord), Vec3::new(c1, y_floor, coord), view_w, view_h);
                }
            }
        }

        // Clean X / Y / Z Coordinate Axis Triad (axis lines only, no floating text labels)
        let ax_o = Vec3::new(-1.82, y_floor, 0.92);
        let ax_len = 2.6 * mm20;
        self.push_seg(&mut axis_x, ax_o, Vec3::new(ax_o.x + ax_len, ax_o.y, ax_o.z), view_w, view_h);
        self.push_seg(&mut axis_y, ax_o, Vec3::new(ax_o.x, ax_o.y + ax_len, ax_o.z), view_w, view_h);
        self.push_seg(&mut axis_z, ax_o, Vec3::new(ax_o.x, ax_o.y, ax_o.z + ax_len), view_w, view_h);

        // =========================================================================
        // UNIT 1 (CENTERED): DEDICATED 4:3 CRT MONITOR (x: -0.89 .. +0.89)
        // =========================================================================

        let light_cfg = self.light_preset.config();
        let crt_right_vis = self.collect_face(
            &mut faces_list,
            [
                Vec3::new(cx1, cy_top, zf),
                Vec3::new(cx1, cy_bot, zf),
                Vec3::new(cx1, cy_bot, zb),
                Vec3::new(cx1, cy_top, zb),
            ],
            false,
            view_w,
            view_h,
        );
        let crt_left_vis = self.collect_face(
            &mut faces_list,
            [
                Vec3::new(cx0, cy_top, zb),
                Vec3::new(cx0, left_y_bot, zb),
                Vec3::new(cx0, left_y_bot, zf),
                Vec3::new(cx0, cy_top, zf),
            ],
            false,
            view_w,
            view_h,
        );
        let crt_top_vis = self.collect_face(
            &mut faces_list,
            [
                Vec3::new(cx0, cy_top, zf),
                Vec3::new(cx1, cy_top, zf),
                Vec3::new(cx1, cy_top, zb),
                Vec3::new(cx0, cy_top, zb),
            ],
            false,
            view_w,
            view_h,
        );
        let crt_bot_vis = self.collect_face(
            &mut faces_list,
            [
                Vec3::new(cx0, cy_bot, zb),
                Vec3::new(cx1, cy_bot, zb),
                Vec3::new(cx1, cy_bot, zf),
                Vec3::new(cx0, cy_bot, zf),
            ],
            false,
            view_w,
            view_h,
        );

        let scr_ox0 = -0.73;
        let scr_ox1 = 0.73;
        let scr_oy_bot = -0.44;
        let scr_oy_top = 0.74;
        let crt_front_vis = self.collect_face(
            &mut faces_list,
            [
                Vec3::new(cx0, cy_top, zf),
                Vec3::new(cx0, scr_oy_top, zf),
                Vec3::new(cx1, scr_oy_top, zf),
                Vec3::new(cx1, cy_top, zf),
            ],
            false,
            view_w,
            view_h,
        );
        self.collect_face(
            &mut faces_list,
            [
                Vec3::new(cx0, scr_oy_top, zf),
                Vec3::new(cx0, scr_oy_bot, zf),
                Vec3::new(scr_ox0, scr_oy_bot, zf),
                Vec3::new(scr_ox0, scr_oy_top, zf),
            ],
            false,
            view_w,
            view_h,
        );
        self.collect_face(
            &mut faces_list,
            [
                Vec3::new(scr_ox1, scr_oy_top, zf),
                Vec3::new(scr_ox1, scr_oy_bot, zf),
                Vec3::new(cx1, scr_oy_bot, zf),
                Vec3::new(cx1, scr_oy_top, zf),
            ],
            false,
            view_w,
            view_h,
        );
        self.collect_face(
            &mut faces_list,
            [
                Vec3::new(cx0, scr_oy_bot, zf),
                Vec3::new(cx0, cy_bot, zf),
                Vec3::new(cx1, cy_bot, zf),
                Vec3::new(cx1, scr_oy_bot, zf),
            ],
            false,
            view_w,
            view_h,
        );

        let z_rec = 0.40;
        let sx = 0.65;
        let sy_top = 0.68;
        let sy_bot = -0.38;
        let surround_outer = [
            Vec3::new(scr_ox0, scr_oy_top, zf),
            Vec3::new(scr_ox1, scr_oy_top, zf),
            Vec3::new(scr_ox1, scr_oy_bot, zf),
            Vec3::new(scr_ox0, scr_oy_bot, zf),
        ];
        let dome_pt = |u: f32, v: f32| -> Vec3 {
            let x = u * sx;
            let y = sy_bot + (v + 1.0) * 0.5 * (sy_top - sy_bot);
            let z = z_rec + 0.058 * (1.0 - u * u * 0.72) * (1.0 - v * v * 0.72);
            Vec3::new(x, y, z)
        };
        let glass_corners = [
            dome_pt(-1.0, 1.0),
            dome_pt(1.0, 1.0),
            dome_pt(1.0, -1.0),
            dome_pt(-1.0, -1.0),
        ];
        let rec_top_q = [surround_outer[0], glass_corners[0], glass_corners[1], surround_outer[1]];
        let rec_right_q = [surround_outer[1], glass_corners[1], glass_corners[2], surround_outer[2]];
        let rec_bot_q = [surround_outer[2], glass_corners[2], glass_corners[3], surround_outer[3]];
        let rec_left_q = [surround_outer[3], glass_corners[3], glass_corners[0], surround_outer[0]];
        let rec_top_vis = self.collect_face(&mut faces_list, rec_top_q, true, view_w, view_h);
        let rec_right_vis = self.collect_face(&mut faces_list, rec_right_q, true, view_w, view_h);
        let rec_bot_vis = self.collect_face(&mut faces_list, rec_bot_q, true, view_w, view_h);
        let rec_left_vis = self.collect_face(&mut faces_list, rec_left_q, true, view_w, view_h);
        if rec_top_vis && light_cfg.shade_top_overhang {
            self.push_quad_parallel_shade(&mut hatch_lines, &rec_top_q, None, false, cam_w, view_w, view_h);
        }
        if rec_left_vis && light_cfg.shade_left_inner {
            self.push_quad_parallel_shade(&mut hatch_lines, &rec_left_q, None, false, cam_w, view_w, view_h);
        }
        if rec_right_vis && light_cfg.shade_right_inner {
            self.push_quad_parallel_shade(&mut hatch_lines, &rec_right_q, None, false, cam_w, view_w, view_h);
        }

        // Tapered rear CRT shroud + classic electron-gun neck housing
        let rx0 = cx0 + 0.28;
        let rx1 = cx1 - 0.28;
        let ry_top = cy_top - 0.24;
        let ry_bot = cy_bot + 0.26;
        let crt_boxy = [
            Vec3::new(cx0, cy_top, zb),
            Vec3::new(cx1, cy_top, zb),
            Vec3::new(cx1, cy_bot, zb),
            Vec3::new(cx0, cy_bot, zb),
        ];
        let crt_rear = [
            Vec3::new(rx0, ry_top, zr),
            Vec3::new(rx1, ry_top, zr),
            Vec3::new(rx1, ry_bot, zr),
            Vec3::new(rx0, ry_bot, zr),
        ];
        let shroud_right_vis = self.collect_face(&mut faces_list, [crt_boxy[1], crt_boxy[2], crt_rear[2], crt_rear[1]], false, view_w, view_h);
        let shroud_left_vis = self.collect_face(&mut faces_list, [crt_rear[0], crt_rear[3], Vec3::new(cx0, left_y_bot, zb), crt_boxy[0]], false, view_w, view_h);
        let shroud_top_vis = self.collect_face(&mut faces_list, [crt_boxy[0], crt_boxy[1], crt_rear[1], crt_rear[0]], false, view_w, view_h);
        let shroud_bot_vis = self.collect_face(&mut faces_list, [crt_rear[3], crt_rear[2], crt_boxy[2], crt_boxy[3]], false, view_w, view_h);
        let shroud_cap_vis = self.collect_face(&mut faces_list, [crt_rear[1], crt_rear[2], crt_rear[3], crt_rear[0]], false, view_w, view_h);

        let neck_base = [
            Vec3::new(-0.24, 0.24, zr),
            Vec3::new(0.24, 0.24, zr),
            Vec3::new(0.24, -0.18, zr),
            Vec3::new(-0.24, -0.18, zr),
        ];
        let neck_tip = [
            Vec3::new(-0.18, 0.19, zn),
            Vec3::new(0.18, 0.19, zn),
            Vec3::new(0.18, -0.13, zn),
            Vec3::new(-0.18, -0.13, zn),
        ];
        let neck_right_vis = self.collect_face(&mut faces_list, [neck_base[1], neck_base[2], neck_tip[2], neck_tip[1]], false, view_w, view_h);
        let neck_left_vis = self.collect_face(&mut faces_list, [neck_tip[0], neck_tip[3], neck_base[3], neck_base[0]], false, view_w, view_h);
        let neck_top_vis = self.collect_face(&mut faces_list, [neck_base[0], neck_base[1], neck_tip[1], neck_tip[0]], false, view_w, view_h);
        let neck_bot_vis = self.collect_face(&mut faces_list, [neck_tip[3], neck_tip[2], neck_base[2], neck_base[3]], false, view_w, view_h);
        let neck_cap_vis = self.collect_face(&mut faces_list, [neck_tip[1], neck_tip[2], neck_tip[3], neck_tip[0]], false, view_w, view_h);

        // =========================================================================
        // UNIT 2 (LEFT): BEVELED WIDER SLIM DUAL-MEDIA COMBO DECK (Ray-occluded by CRT)
        // Aligned cleanly to x = cx0 (-0.89), z = zb..zf (-0.52..0.58), 45-deg top-left bevel
        // =========================================================================
        let bv = 0.055_f32;
        let well_x0 = dx0 + 0.095;
        let well_x1 = dx1 - 0.08;
        let well_z0 = -0.36; // rear hinge axis
        let well_z1 = 0.18;  // front lip lifts upward (0 -> 40 deg)
        let well_open = self.flap_angle_deg > 3.0;
        let well_depth = 16.0 / 180.0; // ~16 mm sunken 3D cassette well cavity
        let well_y_bot = dy_top - well_depth;

        let any_unoccluded = |pts: &[Vec3; 4]| -> bool {
            let center = Vec3::new(
                0.25 * (pts[0].x + pts[1].x + pts[2].x + pts[3].x),
                0.25 * (pts[0].y + pts[1].y + pts[2].y + pts[3].y),
                0.25 * (pts[0].z + pts[1].z + pts[2].z + pts[3].z),
            );
            !Self::point_occluded_by_crt(cam_w, center)
                || pts.iter().any(|p| !Self::point_occluded_by_crt(cam_w, *p))
        };

        let deck_front_main = [
            Vec3::new(dx0 + bv, dy_top, dzf),
            Vec3::new(dx0 + bv, dy_bot, dzf),
            Vec3::new(dx1, dy_bot, dzf),
            Vec3::new(dx1, dy_top, dzf),
        ];
        let deck_front_strip = [
            Vec3::new(dx0, dy_top - bv, dzf),
            Vec3::new(dx0, dy_bot, dzf),
            Vec3::new(dx0 + bv, dy_bot, dzf),
            Vec3::new(dx0 + bv, dy_top - bv, dzf),
        ];
        let deck_front_tri = [
            Vec3::new(dx0, dy_top - bv, dzf),
            Vec3::new(dx0 + bv, dy_top - bv, dzf),
            Vec3::new(dx0 + bv, dy_top, dzf),
            Vec3::new(dx0 + bv, dy_top, dzf),
        ];
        let deck_front_vis = if any_unoccluded(&deck_front_main) || any_unoccluded(&deck_front_strip) {
            let v0 = self.collect_shoebox_face(&mut faces_list, deck_front_main, view_w, view_h);
            let v1 = self.collect_shoebox_face(&mut faces_list, deck_front_strip, view_w, view_h);
            let v2 = self.collect_shoebox_face(&mut faces_list, deck_front_tri, view_w, view_h);
            v0 || v1 || v2
        } else {
            false
        };

        let deck_left_quad = [
            Vec3::new(dx0, dy_top - bv, dzb),
            Vec3::new(dx0, dy_bot, dzb),
            Vec3::new(dx0, dy_bot, dzf),
            Vec3::new(dx0, dy_top - bv, dzf),
        ];
        let deck_left_vis = if any_unoccluded(&deck_left_quad) {
            self.collect_shoebox_face(&mut faces_list, deck_left_quad, view_w, view_h)
        } else {
            false
        };

        let deck_top_vis = if well_open {
            // Split top deck around the open cassette well mouth so the 16 mm sunken cavity is truly cut out
            let top_strips = [
                [
                    Vec3::new(dx0 + bv, dy_top, well_z0),
                    Vec3::new(dx1, dy_top, well_z0),
                    Vec3::new(dx1, dy_top, dzb),
                    Vec3::new(dx0 + bv, dy_top, dzb),
                ],
                [
                    Vec3::new(dx0 + bv, dy_top, dzf),
                    Vec3::new(dx1, dy_top, dzf),
                    Vec3::new(dx1, dy_top, well_z1),
                    Vec3::new(dx0 + bv, dy_top, well_z1),
                ],
                [
                    Vec3::new(dx0 + bv, dy_top, well_z1),
                    Vec3::new(well_x0, dy_top, well_z1),
                    Vec3::new(well_x0, dy_top, well_z0),
                    Vec3::new(dx0 + bv, dy_top, well_z0),
                ],
                [
                    Vec3::new(well_x1, dy_top, well_z1),
                    Vec3::new(dx1, dy_top, well_z1),
                    Vec3::new(dx1, dy_top, well_z0),
                    Vec3::new(well_x1, dy_top, well_z0),
                ],
            ];
            let mut any_t = false;
            for q in top_strips {
                if any_unoccluded(&q) && self.collect_shoebox_face(&mut faces_list, q, view_w, view_h) {
                    any_t = true;
                }
            }
            any_t
        } else {
            let deck_top_quad = [
                Vec3::new(dx0 + bv, dy_top, dzf),
                Vec3::new(dx1, dy_top, dzf),
                Vec3::new(dx1, dy_top, dzb),
                Vec3::new(dx0 + bv, dy_top, dzb),
            ];
            if any_unoccluded(&deck_top_quad) {
                self.collect_shoebox_face(&mut faces_list, deck_top_quad, view_w, view_h)
            } else {
                false
            }
        };

        let deck_bevel_quad = [
            Vec3::new(dx0, dy_top - bv, dzf),
            Vec3::new(dx0 + bv, dy_top, dzf),
            Vec3::new(dx0 + bv, dy_top, dzb),
            Vec3::new(dx0, dy_top - bv, dzb),
        ];
        let deck_bevel_vis = if any_unoccluded(&deck_bevel_quad) {
            self.collect_shoebox_face(&mut faces_list, deck_bevel_quad, view_w, view_h)
        } else {
            false
        };

        let deck_bot_vis = self
            .eval_face(&[
                Vec3::new(dx0, dy_bot, dzb),
                Vec3::new(dx1, dy_bot, dzb),
                Vec3::new(dx1, dy_bot, dzf),
                Vec3::new(dx0, dy_bot, dzf),
            ])
            .is_some();
        let deck_back_vis = self
            .eval_face(&[
                Vec3::new(dx1, dy_top, dzb),
                Vec3::new(dx1, dy_bot, dzb),
                Vec3::new(dx0, dy_bot, dzb),
                Vec3::new(dx0, dy_top - bv, dzb),
            ])
            .is_some();

        let mut faces_shoebox_recess = String::with_capacity(768);
        if deck_top_vis && well_open {
            let well_rec = [
                Vec3::new(well_x0, dy_top, well_z1),
                Vec3::new(well_x1, dy_top, well_z1),
                Vec3::new(well_x1, dy_top, well_z0),
                Vec3::new(well_x0, dy_top, well_z0),
            ];
            if any_unoccluded(&well_rec) && self.eval_face(&well_rec).is_some() {
                self.push_quad_filled(&mut faces_shoebox_recess, &well_rec, view_w, view_h);
            }
        }

        faces_list.sort_by(|a, b| a.0.partial_cmp(&b.0).unwrap_or(std::cmp::Ordering::Equal));
        let mut faces_lit = String::with_capacity(faces_list.len() * 24);
        let mut faces_mid = String::with_capacity(faces_list.len() * 24);
        let mut faces_dim = String::with_capacity(faces_list.len() * 24);
        let mut faces_deck = String::with_capacity(faces_list.len() * 24);
        let mut faces_shoebox = String::with_capacity(faces_list.len() * 24);
        for (_, tier, q) in &faces_list {
            let dst = match *tier {
                4 => &mut faces_shoebox,
                3 => &mut faces_deck,
                2 => &mut faces_lit,
                1 => &mut faces_mid,
                _ => &mut faces_dim,
            };
            let _ = write!(
                dst,
                "M {:.1} {:.1} L {:.1} {:.1} L {:.1} {:.1} L {:.1} {:.1} Z ",
                q[0].0, q[0].1, q[1].0, q[1].1, q[2].0, q[2].1, q[3].0, q[3].1
            );
        }

        // =========================================================================
        // CRT WIREFRAME, DS-STYLE LEDs, BUTTONS & LOWER-RIGHT STATUS PANEL
        // =========================================================================
        let crt_front = [
            Vec3::new(cx0, cy_top, zf),
            Vec3::new(cx1, cy_top, zf),
            Vec3::new(cx1, cy_bot, zf),
            Vec3::new(cx0, cy_bot, zf),
        ];
        let crt_mid = [
            Vec3::new(cx0, cy_top, zm),
            Vec3::new(cx1, cy_top, zm),
            Vec3::new(cx1, cy_bot, zm),
            Vec3::new(cx0, cy_bot, zm),
        ];

        if crt_front_vis || crt_top_vis {
            self.push_seg(&mut cab, crt_front[0], crt_front[1], view_w, view_h);
            self.push_seg(&mut spec, crt_front[0], crt_front[1], view_w, view_h);
        }
        if crt_front_vis || crt_right_vis {
            self.push_seg(&mut cab, crt_front[1], crt_front[2], view_w, view_h);
        }
        if crt_front_vis || crt_bot_vis {
            self.push_seg(&mut cab, crt_front[2], crt_front[3], view_w, view_h);
        }
        if crt_front_vis || crt_left_vis {
            self.push_seg(&mut cab, Vec3::new(cx0, left_y_bot, zf), crt_front[0], view_w, view_h);
        }

        if crt_top_vis || crt_right_vis {
            self.push_seg(&mut cab, crt_front[1], crt_mid[1], view_w, view_h);
            self.push_seg(&mut cab, crt_mid[1], crt_boxy[1], view_w, view_h);
            self.push_seg(&mut spec, crt_front[1], crt_boxy[1], view_w, view_h);
        }
        if crt_bot_vis || crt_right_vis {
            self.push_seg(&mut cab, crt_front[2], crt_mid[2], view_w, view_h);
            self.push_seg(&mut cab, crt_mid[2], crt_boxy[2], view_w, view_h);
        }
        if crt_top_vis || crt_left_vis {
            self.push_seg(&mut cab, crt_front[0], crt_mid[0], view_w, view_h);
            self.push_seg(&mut cab, crt_mid[0], crt_boxy[0], view_w, view_h);
            self.push_seg(&mut spec, crt_front[0], crt_boxy[0], view_w, view_h);
        }
        if crt_top_vis {
            self.push_seg(&mut cab, crt_mid[0], crt_mid[1], view_w, view_h);
            self.push_seg(&mut cab, crt_boxy[0], crt_boxy[1], view_w, view_h);
            for k in 1..=4 {
                let z = zm + (zb - zm) * (k as f32 / 5.0);
                self.push_seg(&mut back, Vec3::new(cx0 + 0.16, cy_top - 0.01, z), Vec3::new(cx1 - 0.16, cy_top - 0.01, z), view_w, view_h);
            }
        }
        if crt_bot_vis {
            self.push_seg(&mut cab, crt_mid[2], crt_mid[3], view_w, view_h);
            self.push_seg(&mut cab, crt_boxy[2], crt_boxy[3], view_w, view_h);
        }
        if crt_right_vis {
            self.push_seg(&mut cab, crt_mid[1], crt_mid[2], view_w, view_h);
            self.push_seg(&mut cab, crt_boxy[1], crt_boxy[2], view_w, view_h);
            for s in 0..6 {
                let y = 0.42 + (s as f32 / 5.0) * 0.34;
                self.push_seg(&mut cab, Vec3::new(cx1, y, zm - 0.04), Vec3::new(cx1, y, zb + 0.06), view_w, view_h);
            }
        }
        if crt_left_vis {
            self.push_seg(&mut cab, Vec3::new(cx0, left_y_bot, zm), crt_mid[0], view_w, view_h);
            self.push_seg(&mut cab, Vec3::new(cx0, left_y_bot, zb), crt_boxy[0], view_w, view_h);
        }

        // Tapered rear CRT shroud & electron-gun neck face-owned wireframe lines
        if shroud_right_vis || shroud_top_vis {
            self.push_seg(&mut cab, crt_boxy[1], crt_rear[1], view_w, view_h);
        }
        if shroud_right_vis || shroud_bot_vis {
            self.push_seg(&mut cab, crt_boxy[2], crt_rear[2], view_w, view_h);
        }
        if shroud_left_vis || shroud_top_vis {
            self.push_seg(&mut cab, crt_boxy[0], crt_rear[0], view_w, view_h);
        }
        if shroud_left_vis || shroud_bot_vis {
            self.push_seg(&mut cab, crt_boxy[3], crt_rear[3], view_w, view_h);
        }
        if shroud_top_vis || shroud_cap_vis {
            self.push_seg(&mut cab, crt_rear[0], crt_rear[1], view_w, view_h);
        }
        if shroud_right_vis || shroud_cap_vis {
            self.push_seg(&mut cab, crt_rear[1], crt_rear[2], view_w, view_h);
        }
        if shroud_bot_vis || shroud_cap_vis {
            self.push_seg(&mut cab, crt_rear[2], crt_rear[3], view_w, view_h);
        }
        if shroud_left_vis || shroud_cap_vis {
            self.push_seg(&mut cab, crt_rear[3], crt_rear[0], view_w, view_h);
        }

        if neck_top_vis || neck_cap_vis {
            self.push_seg_clipped_by_crt(&mut cab, neck_tip[0], neck_tip[1], cam_w, view_w, view_h);
        }
        if neck_right_vis || neck_cap_vis {
            self.push_seg_clipped_by_crt(&mut cab, neck_tip[1], neck_tip[2], cam_w, view_w, view_h);
        }
        if neck_bot_vis || neck_cap_vis {
            self.push_seg_clipped_by_crt(&mut cab, neck_tip[2], neck_tip[3], cam_w, view_w, view_h);
        }
        if neck_left_vis || neck_cap_vis {
            self.push_seg_clipped_by_crt(&mut cab, neck_tip[3], neck_tip[0], cam_w, view_w, view_h);
        }
        if neck_top_vis || neck_right_vis {
            self.push_seg_clipped_by_crt(&mut cab, neck_base[1], neck_tip[1], cam_w, view_w, view_h);
        }
        if neck_bot_vis || neck_right_vis {
            self.push_seg_clipped_by_crt(&mut cab, neck_base[2], neck_tip[2], cam_w, view_w, view_h);
        }
        if neck_top_vis || neck_left_vis {
            self.push_seg_clipped_by_crt(&mut cab, neck_base[0], neck_tip[0], cam_w, view_w, view_h);
        }
        if neck_bot_vis || neck_left_vis {
            self.push_seg_clipped_by_crt(&mut cab, neck_base[3], neck_tip[3], cam_w, view_w, view_h);
        }
        if shroud_cap_vis || neck_top_vis {
            self.push_seg_clipped_by_crt(&mut cab, neck_base[0], neck_base[1], cam_w, view_w, view_h);
        }
        if shroud_cap_vis || neck_right_vis {
            self.push_seg_clipped_by_crt(&mut cab, neck_base[1], neck_base[2], cam_w, view_w, view_h);
        }
        if shroud_cap_vis || neck_bot_vis {
            self.push_seg_clipped_by_crt(&mut cab, neck_base[2], neck_base[3], cam_w, view_w, view_h);
        }
        if shroud_cap_vis || neck_left_vis {
            self.push_seg_clipped_by_crt(&mut cab, neck_base[3], neck_base[0], cam_w, view_w, view_h);
        }
        if neck_right_vis {
            for k in 0..3 {
                let y = -0.08 + k as f32 * 0.09;
                self.push_seg_clipped_by_crt(&mut engravings, Vec3::new(0.22, y, zr - 0.04), Vec3::new(0.19, y, zn + 0.04), cam_w, view_w, view_h);
            }
        }
        if neck_left_vis {
            for k in 0..3 {
                let y = -0.08 + k as f32 * 0.09;
                self.push_seg_clipped_by_crt(&mut engravings, Vec3::new(-0.22, y, zr - 0.04), Vec3::new(-0.19, y, zn + 0.04), cam_w, view_w, view_h);
            }
        }
        if neck_cap_vis {
            for k in 0..3 {
                let y = -0.07 + k as f32 * 0.08;
                self.push_seg_clipped_by_crt(&mut engravings, Vec3::new(-0.12, y, zn), Vec3::new(0.12, y, zn), cam_w, view_w, view_h);
            }
        }

        let led_pwr_on = self.power_on;
        let led_sig_on = self.power_on
            && (self.live_streaming
                || self.live_dcd_armed
                || (self.phantom_tape_loaded && (!self.snake_boot_active || self.snake_boot_play_triggered)));
        let led_dcd_on = self.power_on && (self.live_dcd_armed || self.buf_ms > 0);

        let pwr_btn_pts = [
            Vec3::new(-0.73, -0.575, zf - 0.004),
            Vec3::new(-0.51, -0.575, zf - 0.004),
            Vec3::new(-0.51, -0.685, zf - 0.004),
            Vec3::new(-0.73, -0.685, zf - 0.004),
        ];
        let vbi_btn_pts = [
            Vec3::new(-0.46, -0.575, zf - 0.004),
            Vec3::new(-0.24, -0.575, zf - 0.004),
            Vec3::new(-0.24, -0.685, zf - 0.004),
            Vec3::new(-0.46, -0.685, zf - 0.004),
        ];
        let rst_btn_pts = [
            Vec3::new(-0.19, -0.575, zf - 0.004),
            Vec3::new(0.03, -0.575, zf - 0.004),
            Vec3::new(0.03, -0.685, zf - 0.004),
            Vec3::new(-0.19, -0.685, zf - 0.004),
        ];
        let disp_pts = [
            Vec3::new(0.16, -0.54, zf),
            Vec3::new(0.80, -0.54, zf),
            Vec3::new(0.80, -0.72, zf),
            Vec3::new(0.16, -0.72, zf),
        ];
        let hidden_btn_pts = [
            Vec3::new(0.084, -0.575, zf),
            Vec3::new(0.156, -0.575, zf),
            Vec3::new(0.156, -0.685, zf),
            Vec3::new(0.084, -0.685, zf),
        ];
        let pwr_rect = self.project_bbox(&pwr_btn_pts, view_w, view_h, 0.010);
        let vbi_rect = self.project_bbox(&vbi_btn_pts, view_w, view_h, 0.010);
        let svc_rect = self.project_bbox(&rst_btn_pts, view_w, view_h, 0.010);
        let disp_rect = self.project_bbox(&disp_pts, view_w, view_h, 0.0);

        let push_btn_ripple = |buf: &mut String, pts: &[Vec3; 4], r_t: f32, clip_crt: bool| {
            if r_t >= 1.0 {
                return;
            }
            let cx = 0.25 * (pts[0].x + pts[1].x + pts[2].x + pts[3].x);
            let cy = 0.25 * (pts[0].y + pts[1].y + pts[2].y + pts[3].y);
            let cz = 0.25 * (pts[0].z + pts[1].z + pts[2].z + pts[3].z);
            let ease = 1.0 - (1.0 - r_t) * (1.0 - r_t);
            let scale = 0.14 + 0.86 * ease;
            let ring_pts = [
                Vec3::new(cx + (pts[0].x - cx) * scale, cy + (pts[0].y - cy) * scale, cz + (pts[0].z - cz) * scale + 0.002),
                Vec3::new(cx + (pts[1].x - cx) * scale, cy + (pts[1].y - cy) * scale, cz + (pts[1].z - cz) * scale + 0.002),
                Vec3::new(cx + (pts[2].x - cx) * scale, cy + (pts[2].y - cy) * scale, cz + (pts[2].z - cz) * scale + 0.002),
                Vec3::new(cx + (pts[3].x - cx) * scale, cy + (pts[3].y - cy) * scale, cz + (pts[3].z - cz) * scale + 0.002),
            ];
            if clip_crt {
                self.push_loop_clipped_by_crt(buf, &ring_pts, cam_w, view_w, view_h);
            } else {
                self.push_loop(buf, &ring_pts, view_w, view_h);
            }
            if r_t < 0.72 {
                let s2 = scale * 0.56;
                let inner_pts = [
                    Vec3::new(cx + (pts[0].x - cx) * s2, cy + (pts[0].y - cy) * s2, cz + (pts[0].z - cz) * s2 + 0.002),
                    Vec3::new(cx + (pts[1].x - cx) * s2, cy + (pts[1].y - cy) * s2, cz + (pts[1].z - cz) * s2 + 0.002),
                    Vec3::new(cx + (pts[2].x - cx) * s2, cy + (pts[2].y - cy) * s2, cz + (pts[2].z - cz) * s2 + 0.002),
                    Vec3::new(cx + (pts[3].x - cx) * s2, cy + (pts[3].y - cy) * s2, cz + (pts[3].z - cz) * s2 + 0.002),
                ];
                if clip_crt {
                    self.push_loop_clipped_by_crt(buf, &inner_pts, cam_w, view_w, view_h);
                } else {
                    self.push_loop(buf, &inner_pts, view_w, view_h);
                }
            }
        };

        if crt_front_vis {
            push_btn_ripple(&mut btn_ripples, &pwr_btn_pts, self.btn_ripples[0], false);
            push_btn_ripple(&mut btn_ripples, &vbi_btn_pts, self.btn_ripples[1], false);
            push_btn_ripple(&mut btn_ripples, &rst_btn_pts, self.btn_ripples[2], false);
        }

        if crt_front_vis {
            self.push_seg(&mut cab, Vec3::new(cx0, scr_oy_bot - 0.02, zf), Vec3::new(cx1, scr_oy_bot - 0.02, zf), view_w, view_h);
            self.push_seg(&mut spec, Vec3::new(cx0, scr_oy_bot - 0.02, zf), Vec3::new(cx1, scr_oy_bot - 0.02, zf), view_w, view_h);

            // Recessed horizontal lower-bezel button bay housing 3 evenly spaced, ordered buttons (PWR, VBI, RST)
            let bay_outer = [
                Vec3::new(-0.78, -0.54, zf),
                Vec3::new(0.08, -0.54, zf),
                Vec3::new(0.08, -0.72, zf),
                Vec3::new(-0.78, -0.72, zf),
            ];
            let bay_inner = [
                Vec3::new(-0.76, -0.556, zf - 0.022),
                Vec3::new(0.06, -0.556, zf - 0.022),
                Vec3::new(0.06, -0.704, zf - 0.022),
                Vec3::new(-0.76, -0.704, zf - 0.022),
            ];
            self.push_quad_filled(&mut faces_deck, &bay_outer, view_w, view_h);
            if light_cfg.shade_top_overhang {
                let bay_shadow = [
                    bay_inner[0],
                    Vec3::new(bay_inner[0].x, bay_inner[0].y + (bay_inner[3].y - bay_inner[0].y) * 0.45, bay_inner[0].z),
                    Vec3::new(bay_inner[1].x, bay_inner[1].y + (bay_inner[2].y - bay_inner[1].y) * 0.45, bay_inner[1].z),
                    bay_inner[1],
                ];
                self.push_quad_parallel_shade(&mut hatch_lines, &bay_shadow, None, false, cam_w, view_w, view_h);
            }
            self.push_loop(&mut ctrl, &bay_outer, view_w, view_h);
            self.push_loop(&mut cab, &bay_inner, view_w, view_h);
            for ci in 0..4 {
                self.push_seg(&mut cab, bay_outer[ci], bay_inner[ci], view_w, view_h);
            }

            for (pts, is_crimson, x_mid, lbl) in [
                (&pwr_btn_pts, true, -0.62_f32, "PWR"),
                (&vbi_btn_pts, false, -0.35_f32, "VBI"),
                (&rst_btn_pts, true, -0.08_f32, "RST"),
            ] {
                let dst = if is_crimson { &mut accent } else { &mut ctrl };
                let base = [
                    Vec3::new(pts[0].x, pts[0].y, zf - 0.020),
                    Vec3::new(pts[1].x, pts[1].y, zf - 0.020),
                    Vec3::new(pts[2].x, pts[2].y, zf - 0.020),
                    Vec3::new(pts[3].x, pts[3].y, zf - 0.020),
                ];
                self.push_loop(&mut cab, &base, view_w, view_h);
                for ci in 0..4 {
                    self.push_seg(&mut cab, base[ci], pts[ci], view_w, view_h);
                }
                self.push_loop(dst, pts, view_w, view_h);
                self.push_plane_vector_text(
                    &mut engravings,
                    lbl,
                    Vec3::new(x_mid - 0.036, -0.525, zf),
                    Vec3::new(1.0, 0.0, 0.0),
                    Vec3::new(0.0, 1.0, 0.0),
                    0.016,
                    0.024,
                    false,
                    cam_w,
                    view_w,
                    view_h,
                );
            }
            self.push_loop(&mut ctrl, &disp_pts, view_w, view_h);

            // Subtle unlabeled micro-service latch tucked cleanly between button bay and flip-disc display (triggers Vector Snake)
            let hidden_vis_pts = [
                Vec3::new(0.096, -0.598, zf),
                Vec3::new(0.144, -0.598, zf),
                Vec3::new(0.144, -0.662, zf),
                Vec3::new(0.096, -0.662, zf),
            ];
            self.push_loop(&mut engravings, &hidden_vis_pts, view_w, view_h);
            for hy in [-0.618_f32, -0.642] {
                self.push_seg(&mut engravings, Vec3::new(0.106, hy, zf), Vec3::new(0.134, hy, zf), view_w, view_h);
            }
            if self.snake.active || self.snake_boot_active {
                let pip = [
                    Vec3::new(0.111, -0.620, zf + 0.002),
                    Vec3::new(0.129, -0.620, zf + 0.002),
                    Vec3::new(0.129, -0.640, zf + 0.002),
                    Vec3::new(0.111, -0.640, zf + 0.002),
                ];
                self.push_loop(&mut ctrl, &pip, view_w, view_h);
            }

            // True 3D perspective-projected 5x5 flip-disc matrix inside disp_pts
            let disp_txt = if !self.power_on {
                "OFF".to_string()
            } else if self.snake_boot_active {
                "BOOT SNK".to_string()
            } else if self.snake.active {
                match self.snake.screen {
                    SnakeScreen::MainMenu => format!("MENU {:03}", self.snake.high_score.min(999)),
                    SnakeScreen::Options => format!("OPTS {:03}", self.snake.high_score.min(999)),
                    SnakeScreen::Playing => {
                        let tag = if self.snake.game_over {
                            "OVER"
                        } else if self.snake.paused {
                            "HOLD"
                        } else {
                            "PLAY"
                        };
                        format!("{} {:03}", tag, self.snake.score.min(999))
                    }
                }
            } else {
                format!("{:<4} {:02}MS", self.status_code, (self.buf_ms.clamp(0, 99)))
            };
            self.push_flip_disc_text(&mut flip_discs, &disp_txt, 0.18, 0.78, -0.58, -0.68, zf, view_w, view_h);

            // Upper-left "REELY" brand stencil on CRT front bezel
            self.push_plane_vector_text(
                &mut engravings,
                "REELY",
                Vec3::new(-0.84, 0.772, zf),
                Vec3::new(1.0, 0.0, 0.0),
                Vec3::new(0.0, 1.0, 0.0),
                0.026,
                0.046,
                false,
                cam_w,
                view_w,
                view_h,
            );

            // Top-center hairline crack & band-aid slap hitbox on CRT front bezel
            let ba_ang = -0.192_f32; // -11 deg
            let ba_ca = ba_ang.cos();
            let ba_sa = ba_ang.sin();
            let in_bandaid = |p: Vec3| -> bool {
                let dx = p.x;
                let dy = p.y - 0.802;
                let lx = dx * ba_ca + dy * ba_sa;
                let ly = -dx * ba_sa + dy * ba_ca;
                lx.abs() < 0.118 && ly.abs() < 0.032 && (lx.abs() + ly.abs()) < 0.134
            };
            let push_crack_clipped = |buf: &mut String, a: Vec3, b: Vec3| {
                let subs = 14;
                for s in 0..subs {
                    let t0 = s as f32 / subs as f32;
                    let t1 = (s + 1) as f32 / subs as f32;
                    let tm = 0.5 * (t0 + t1);
                    let mid = Vec3::new(
                        a.x + (b.x - a.x) * tm,
                        a.y + (b.y - a.y) * tm,
                        a.z + (b.z - a.z) * tm,
                    );
                    if in_bandaid(mid) {
                        continue;
                    }
                    let p0 = Vec3::new(
                        a.x + (b.x - a.x) * t0,
                        a.y + (b.y - a.y) * t0,
                        a.z + (b.z - a.z) * t0,
                    );
                    let p1 = Vec3::new(
                        a.x + (b.x - a.x) * t1,
                        a.y + (b.y - a.y) * t1,
                        a.z + (b.z - a.z) * t1,
                    );
                    self.push_seg(buf, p0, p1, view_w, view_h);
                }
            };

            let crack_trunk = [
                Vec3::new(-0.018, cy_top, zf),
                Vec3::new(0.012, 0.826, zf),
                Vec3::new(-0.014, 0.792, zf),
                Vec3::new(0.016, 0.758, zf),
                Vec3::new(0.002, scr_oy_top, zf),
            ];
            for w in crack_trunk.windows(2) {
                push_crack_clipped(&mut crack_edges, w[0], w[1]);
            }
            let crack_fork_r = [
                Vec3::new(0.012, 0.826, zf),
                Vec3::new(0.068, 0.814, zf),
                Vec3::new(0.104, 0.798, zf),
            ];
            for w in crack_fork_r.windows(2) {
                push_crack_clipped(&mut crack_edges, w[0], w[1]);
            }
            let crack_fork_l = [
                Vec3::new(-0.014, 0.792, zf),
                Vec3::new(-0.068, 0.778, zf),
                Vec3::new(-0.098, 0.768, zf),
            ];
            for w in crack_fork_l.windows(2) {
                push_crack_clipped(&mut crack_edges, w[0], w[1]);
            }
            if crt_top_vis {
                let roof_crack = [
                    Vec3::new(-0.018, cy_top, zf),
                    Vec3::new(-0.004, cy_top, zf - 0.065),
                    Vec3::new(-0.022, cy_top, zf - 0.130),
                ];
                for w in roof_crack.windows(2) {
                    self.push_seg(&mut crack_edges, w[0], w[1], view_w, view_h);
                }
            }

            let ba_pt = |lx: f32, ly: f32| -> Vec3 {
                Vec3::new(
                    lx * ba_ca - ly * ba_sa,
                    0.802 + lx * ba_sa + ly * ba_ca,
                    zf + 0.002,
                )
            };
            let ba_outline = [
                ba_pt(-0.096, 0.032),
                ba_pt(0.096, 0.032),
                ba_pt(0.118, 0.016),
                ba_pt(0.118, -0.016),
                ba_pt(0.096, -0.032),
                ba_pt(-0.096, -0.032),
                ba_pt(-0.118, -0.016),
                ba_pt(-0.118, 0.016),
            ];
            for (i, p) in ba_outline.iter().enumerate() {
                let (sx, sy, _) = self.project(*p, view_w, view_h);
                if i == 0 {
                    let _ = write!(bandaid_fill, "M {:.1} {:.1} ", sx, sy);
                } else {
                    let _ = write!(bandaid_fill, "L {:.1} {:.1} ", sx, sy);
                }
            }
            bandaid_fill.push_str("Z ");
            self.push_loop(&mut bandaid_edges, &ba_outline, view_w, view_h);
            let ba_gauze = [
                ba_pt(-0.042, 0.023),
                ba_pt(0.042, 0.023),
                ba_pt(0.042, -0.023),
                ba_pt(-0.042, -0.023),
            ];
            self.push_loop(&mut bandaid_edges, &ba_gauze, view_w, view_h);
            for &px in &[-0.088_f32, -0.066, 0.066, 0.088] {
                self.push_seg(&mut bandaid_edges, ba_pt(px, -0.012), ba_pt(px, 0.012), view_w, view_h);
            }

            if self.crt_scanlines_glow && !self.reduced_motion {
                self.push_bezel_phosphor(&mut phos, &crt_front, self.phosphor_phase, 0.12, view_w, view_h);
            }
        }

        let slap_pts = [
            Vec3::new(-0.22, cy_top + 0.02, zf),
            Vec3::new(0.22, cy_top + 0.02, zf),
            Vec3::new(0.22, scr_oy_top, zf),
            Vec3::new(-0.22, scr_oy_top, zf),
        ];
        let slap_rect = self.project_bbox(&slap_pts, view_w, view_h, 0.016);

        // Edge-recessed Nintendo DS-style light-pipe status LEDs (PWR, SIG, DCD) on CRT lower-right edge bevel:
        // Front view (yaw <= 20 deg): only subtle ambient glow peeks from the edge;
        // Rotated right (yaw > 20 deg): reveals the crisp recessed light-pipe channel & slots.
        let yaw_deg_signed = self.yaw.to_degrees();
        let ds_leds = [
            (-0.555_f32, -0.588_f32, led_pwr_on, 0usize, "P"),
            (-0.615_f32, -0.648_f32, led_sig_on, 1usize, "S"),
            (-0.675_f32, -0.708_f32, led_dcd_on, 2usize, "D"),
        ];
        if yaw_deg_signed <= 20.0 && crt_front_vis {
            if self.crt_scanlines_glow {
                for (y_top, y_bot, active, idx, _) in ds_leds {
                    if active || idx == 0 {
                        let sliver = [
                            Vec3::new(cx1 - 0.008, y_top, zf + 0.002),
                            Vec3::new(cx1 + 0.012, y_top, zf + 0.002),
                            Vec3::new(cx1 + 0.012, y_bot, zf + 0.002),
                            Vec3::new(cx1 - 0.008, y_bot, zf + 0.002),
                        ];
                        let glow_dst = match idx {
                            0 => &mut led_pwr_glow,
                            1 => &mut led_sig_glow,
                            _ => &mut led_dcd_glow,
                        };
                        self.push_quad_filled(glow_dst, &sliver, view_w, view_h);
                    }
                }
            }
        } else if yaw_deg_signed > 20.0 && crt_right_vis {
            let chan_outer = [
                Vec3::new(cx1, -0.530, 0.572),
                Vec3::new(cx1, -0.530, 0.452),
                Vec3::new(cx1, -0.735, 0.452),
                Vec3::new(cx1, -0.735, 0.572),
            ];
            let chan_inner = [
                Vec3::new(cx1 - 0.014, -0.540, 0.564),
                Vec3::new(cx1 - 0.014, -0.540, 0.460),
                Vec3::new(cx1 - 0.014, -0.725, 0.460),
                Vec3::new(cx1 - 0.014, -0.725, 0.564),
            ];
            self.push_quad_filled(&mut faces_deck, &chan_outer, view_w, view_h);
            self.push_loop(&mut ctrl, &chan_outer, view_w, view_h);
            self.push_loop(&mut cab, &chan_inner, view_w, view_h);
            for ci in 0..4 {
                self.push_seg(&mut cab, chan_outer[ci], chan_inner[ci], view_w, view_h);
            }

            for (y_top, y_bot, active, idx, lbl) in ds_leds {
                let pipe_outer = [
                    Vec3::new(cx1 - 0.008, y_top, 0.556),
                    Vec3::new(cx1 - 0.008, y_top, 0.474),
                    Vec3::new(cx1 - 0.008, y_bot, 0.474),
                    Vec3::new(cx1 - 0.008, y_bot, 0.556),
                ];
                self.push_loop(&mut ctrl, &pipe_outer, view_w, view_h);
                if active || idx == 0 {
                    let (core_dst, glow_dst) = match idx {
                        0 => (&mut led_pwr, &mut led_pwr_glow),
                        1 => (&mut led_sig, &mut led_sig_glow),
                        _ => (&mut led_dcd, &mut led_dcd_glow),
                    };
                    if self.crt_scanlines_glow {
                        self.push_quad_filled(glow_dst, &pipe_outer, view_w, view_h);
                    }
                    self.push_quad_filled(core_dst, &pipe_outer, view_w, view_h);
                }
                self.push_plane_vector_text(
                    &mut engravings,
                    lbl,
                    Vec3::new(cx1 + 0.002, y_bot + 0.005, 0.440),
                    Vec3::new(0.0, 0.0, -1.0),
                    Vec3::new(0.0, 1.0, 0.0),
                    0.014,
                    0.022,
                    false,
                    cam_w,
                    view_w,
                    view_h,
                );
            }
        }

        // 4 compact recessed rotary dials (2x2 layout, lowered to leave room above) with flip-dot numeric readouts
        let k1_c = Vec3::new(cx1, -0.06, 0.02);
        let k2_c = Vec3::new(cx1, -0.06, -0.30);
        let k3_c = Vec3::new(cx1, -0.44, 0.02);
        let k4_c = Vec3::new(cx1, -0.44, -0.30);
        if crt_right_vis {
            let sync_txt = format!("{:02}MS", self.buf_ms.clamp(0, 999));
            let trim_txt = if self.is_cd {
                format!("{:.1}X", self.cd_rate)
            } else {
                format!("{:+03}", self.trim_val)
            };
            let gain_txt = format!("{}%", (self.knob3_norm * 100.0).round() as i32);
            let bias_txt = format!("{:.1}", (self.knob4_norm - 0.5) * 10.0);

            for (center, norm, lbl, val_txt) in [
                (k1_c, self.knob1_norm, "SYNC", sync_txt),
                (k2_c, self.knob2_norm, "TRIM", trim_txt),
                (k3_c, self.knob3_norm, "GAIN", gain_txt),
                (k4_c, self.knob4_norm, "BIAS", bias_txt),
            ] {
                self.push_knob_right(
                    &mut ctrl,
                    &mut knob_caps,
                    &mut knob_notches,
                    &mut faces_deck,
                    &mut engravings,
                    &mut hatch_lines,
                    center,
                    0.060,
                    0.044,
                    norm,
                    view_w,
                    view_h,
                );
                // Recessed flip-dot numeric readout bay directly above each dial
                let bay_pts = [
                    Vec3::new(cx1 + 0.001, center.y + 0.146, center.z + 0.088),
                    Vec3::new(cx1 + 0.001, center.y + 0.146, center.z - 0.088),
                    Vec3::new(cx1 + 0.001, center.y + 0.096, center.z - 0.088),
                    Vec3::new(cx1 + 0.001, center.y + 0.096, center.z + 0.088),
                ];
                self.push_quad_filled(&mut faces_deck, &bay_pts, view_w, view_h);
                self.push_loop(&mut ctrl, &bay_pts, view_w, view_h);
                self.push_flip_disc_plane(
                    &mut flip_discs,
                    &val_txt,
                    Vec3::new(cx1 + 0.002, center.y + 0.140, center.z + 0.078),
                    Vec3::new(0.0, 0.0, -1.0),
                    Vec3::new(0.0, -1.0, 0.0),
                    0.156,
                    0.038,
                    view_w,
                    view_h,
                );
                self.push_plane_vector_text(
                    &mut engravings,
                    lbl,
                    Vec3::new(cx1 + 0.002, center.y - 0.114, center.z + 0.040),
                    Vec3::new(0.0, 0.0, -1.0),
                    Vec3::new(0.0, 1.0, 0.0),
                    0.015,
                    0.022,
                    false,
                    cam_w,
                    view_w,
                    view_h,
                );
            }
        }
        let knob_bbox = |c: Vec3| -> (f32, f32, f32, f32) {
            let r = 0.088_f32;
            let pts = [
                Vec3::new(c.x - 0.015, c.y - r, c.z - r),
                Vec3::new(c.x - 0.015, c.y - r, c.z + r),
                Vec3::new(c.x - 0.015, c.y + r, c.z - r),
                Vec3::new(c.x - 0.015, c.y + r, c.z + r),
                Vec3::new(c.x + 0.055, c.y - r, c.z - r),
                Vec3::new(c.x + 0.055, c.y - r, c.z + r),
                Vec3::new(c.x + 0.055, c.y + r, c.z - r),
                Vec3::new(c.x + 0.055, c.y + r, c.z + r),
            ];
            self.project_bbox(&pts, view_w, view_h, 0.020)
        };
        let knob1_rect = if crt_right_vis { knob_bbox(k1_c) } else { (0.0, 0.0, 0.0, 0.0) };
        let knob2_rect = if crt_right_vis { knob_bbox(k2_c) } else { (0.0, 0.0, 0.0, 0.0) };
        let knob3_rect = if crt_right_vis { knob_bbox(k3_c) } else { (0.0, 0.0, 0.0, 0.0) };
        let knob4_rect = if crt_right_vis { knob_bbox(k4_c) } else { (0.0, 0.0, 0.0, 0.0) };

        // Curved 4:3 CRT Glass Frame & Recess Walls
        if crt_front_vis || rec_top_vis {
            self.push_seg(&mut scr, surround_outer[0], surround_outer[1], view_w, view_h);
        }
        if crt_front_vis || rec_right_vis {
            self.push_seg(&mut scr, surround_outer[1], surround_outer[2], view_w, view_h);
        }
        if crt_front_vis || rec_bot_vis {
            self.push_seg(&mut scr, surround_outer[2], surround_outer[3], view_w, view_h);
        }
        if crt_front_vis || rec_left_vis {
            self.push_seg(&mut scr, surround_outer[3], surround_outer[0], view_w, view_h);
        }
        if rec_top_vis || rec_left_vis {
            self.push_seg(&mut scr, surround_outer[0], glass_corners[0], view_w, view_h);
        }
        if rec_top_vis || rec_right_vis {
            self.push_seg(&mut scr, surround_outer[1], glass_corners[1], view_w, view_h);
        }
        if rec_bot_vis || rec_right_vis {
            self.push_seg(&mut scr, surround_outer[2], glass_corners[2], view_w, view_h);
        }
        if rec_bot_vis || rec_left_vis {
            self.push_seg(&mut scr, surround_outer[3], glass_corners[3], view_w, view_h);
        }

        let segs = 8;
        let yaw_abs_deg = self.yaw.to_degrees().abs();
        let pitch_abs_deg = self.pitch.to_degrees().abs();
        let perf_paused = self.performance_mode && yaw_abs_deg > 20.0;
        let bsod_active = self.power_on && !perf_paused && self.bsod_t < 1.0;
        let soft_blank = self.soft_reset_t < 0.45;
        let fuzz_blank = !bsod_active && self.slap_t >= 0.28 && self.slap_t < 0.78;
        let takeover_fuzz_active = self.power_on
            && !perf_paused
            && !bsod_active
            && !soft_blank
            && !fuzz_blank
            && self.takeover_fuzz_t < 1.0;
        let media_fuzz_active = !self.has_real_live_frame
            && self.power_on
            && !perf_paused
            && !bsod_active
            && !soft_blank
            && !fuzz_blank
            && !takeover_fuzz_active
            && self.media_fuzz_t < 1.0;
        let snake_showing = self.snake.active
            && self.power_on
            && !perf_paused
            && !bsod_active
            && !soft_blank
            && !fuzz_blank
            && !takeover_fuzz_active
            && !media_fuzz_active;
        let video_overlay_vis = self.view_mode == 0
            && crt_front_vis
            && yaw_abs_deg <= 22.0
            && pitch_abs_deg <= 4.0
            && self.power_on
            && !perf_paused
            && !bsod_active
            && !soft_blank
            && !fuzz_blank
            && !takeover_fuzz_active
            && !media_fuzz_active
            && !self.snake.active
            && !self.snake_boot_active;
        let video_showing = self.video_active && video_overlay_vis;
        if crt_front_vis {
            // Nearly opaque dark-obsidian curved glass backing polygon to block 20x20 mm floor grid bleed-through
            let mut back_idx = 0;
            for s in 0..segs {
                let u = -1.0 + (s as f32 / segs as f32) * 2.0;
                let (sx, sy, _) = self.project(dome_pt(u, 1.0), view_w, view_h);
                let _ = write!(screen_backing, "{} {:.1} {:.1} ", if back_idx == 0 { "M" } else { "L" }, sx, sy);
                back_idx += 1;
            }
            for s in 0..segs {
                let v = 1.0 - (s as f32 / segs as f32) * 2.0;
                let (sx, sy, _) = self.project(dome_pt(1.0, v), view_w, view_h);
                let _ = write!(screen_backing, "L {:.1} {:.1} ", sx, sy);
            }
            for s in 0..segs {
                let u = 1.0 - (s as f32 / segs as f32) * 2.0;
                let (sx, sy, _) = self.project(dome_pt(u, -1.0), view_w, view_h);
                let _ = write!(screen_backing, "L {:.1} {:.1} ", sx, sy);
            }
            for s in 0..segs {
                let v = -1.0 + (s as f32 / segs as f32) * 2.0;
                let (sx, sy, _) = self.project(dome_pt(-1.0, v), view_w, view_h);
                let _ = write!(screen_backing, "L {:.1} {:.1} ", sx, sy);
            }
            screen_backing.push_str("Z ");

            let hide_inner_grid = video_showing || snake_showing || media_fuzz_active || takeover_fuzz_active;
            if !perf_paused {
                for row in 0..=6 {
                    let v = -1.0 + (row as f32 / 6.0) * 2.0;
                    if row != 0 && row != 6 && hide_inner_grid {
                        continue;
                    }
                    let dst = if row == 0 || row == 6 { &mut scr } else { &mut screen_grid };
                    for s in 0..segs {
                        let u0 = -1.0 + (s as f32 / segs as f32) * 2.0;
                        let u1 = -1.0 + ((s + 1) as f32 / segs as f32) * 2.0;
                        self.push_seg(dst, dome_pt(u0, v), dome_pt(u1, v), view_w, view_h);
                    }
                }
                for col in 0..=6 {
                    let u = -1.0 + (col as f32 / 6.0) * 2.0;
                    if col != 0 && col != 6 && hide_inner_grid {
                        continue;
                    }
                    let dst = if col == 0 || col == 6 { &mut scr } else { &mut screen_grid };
                    for s in 0..segs {
                        let v0 = -1.0 + (s as f32 / segs as f32) * 2.0;
                        let v1 = -1.0 + ((s + 1) as f32 / segs as f32) * 2.0;
                        self.push_seg(dst, dome_pt(u, v0), dome_pt(u, v1), view_w, view_h);
                    }
                }
            } else {
                self.push_loop(&mut scr, &glass_corners, view_w, view_h);
            }

            // Screen states: BSOD -> soft reset flash -> hand-slam fuzz -> takeover/media fuzz -> Vector Snake -> active video -> terminal
            let acquiring = self.power_on
                && !perf_paused
                && !bsod_active
                && !soft_blank
                && !fuzz_blank
                && !takeover_fuzz_active
                && !media_fuzz_active
                && !snake_showing
                && !video_showing
                && self.acquire_t < 1.0;

            if bsod_active {
                self.push_dome_terminal_line(&mut screen_text, ":(", -0.82, 0.56, 0.34, 0.80, &dome_pt, view_w, view_h);
                self.push_dome_terminal_line(
                    &mut screen_text,
                    "REELY IS CONSIDERING YOUR OPTIONS,",
                    -0.82,
                    0.12,
                    0.068,
                    0.86,
                    &dome_pt,
                    view_w,
                    view_h,
                );
                self.push_dome_terminal_line(
                    &mut screen_text,
                    "PLEASE HANG ON.",
                    -0.82,
                    -0.04,
                    0.068,
                    0.86,
                    &dome_pt,
                    view_w,
                    view_h,
                );
                let prog = (self.bsod_t / 0.90).clamp(0.0, 1.0);
                let pct = (prog * 100.0).round() as i32;
                let pct_line = format!("{}% COMPLETE", pct);
                self.push_dome_terminal_line(&mut screen_text, &pct_line, -0.82, -0.30, 0.072, 0.86, &dome_pt, view_w, view_h);

                // Curved 3D progress bar on CRT glass
                let bar_u0 = -0.82_f32;
                let bar_u1 = 0.78_f32;
                let bar_vt = -0.43_f32;
                let bar_vb = -0.50_f32;
                for s in 0..segs {
                    let u0 = bar_u0 + (s as f32 / segs as f32) * (bar_u1 - bar_u0);
                    let u1 = bar_u0 + ((s + 1) as f32 / segs as f32) * (bar_u1 - bar_u0);
                    let mut pt0 = dome_pt(u0, bar_vt);
                    let mut pt1 = dome_pt(u1, bar_vt);
                    let mut pb0 = dome_pt(u0, bar_vb);
                    let mut pb1 = dome_pt(u1, bar_vb);
                    pt0.z += 0.004;
                    pt1.z += 0.004;
                    pb0.z += 0.004;
                    pb1.z += 0.004;
                    self.push_seg(&mut screen_text, pt0, pt1, view_w, view_h);
                    self.push_seg(&mut screen_text, pb0, pb1, view_w, view_h);
                }
                let mut pl0 = dome_pt(bar_u0, bar_vt);
                let mut pl1 = dome_pt(bar_u0, bar_vb);
                let mut pr0 = dome_pt(bar_u1, bar_vt);
                let mut pr1 = dome_pt(bar_u1, bar_vb);
                pl0.z += 0.004;
                pl1.z += 0.004;
                pr0.z += 0.004;
                pr1.z += 0.004;
                self.push_seg(&mut screen_text, pl0, pl1, view_w, view_h);
                self.push_seg(&mut screen_text, pr0, pr1, view_w, view_h);

                let fill_u1 = bar_u0 + (bar_u1 - bar_u0) * prog;
                let fill_steps = ((prog * segs as f32).ceil() as usize).max(1);
                for s in 0..fill_steps {
                    let u0 = bar_u0 + (s as f32 / fill_steps as f32) * (fill_u1 - bar_u0);
                    let u1 = bar_u0 + ((s + 1) as f32 / fill_steps as f32) * (fill_u1 - bar_u0);
                    let mut pm0 = dome_pt(u0, 0.5 * (bar_vt + bar_vb));
                    let mut pm1 = dome_pt(u1, 0.5 * (bar_vt + bar_vb));
                    pm0.z += 0.005;
                    pm1.z += 0.005;
                    self.push_seg(&mut screen_text, pm0, pm1, view_w, view_h);
                }
                if self.bsod_t < 0.04 {
                    for s in 0..segs {
                        let u0 = -0.92 + (s as f32 / segs as f32) * 1.84;
                        let u1 = -0.92 + ((s + 1) as f32 / segs as f32) * 1.84;
                        let mut p0 = dome_pt(u0, 0.0);
                        let mut p1 = dome_pt(u1, 0.0);
                        p0.z += 0.006;
                        p1.z += 0.006;
                        self.push_seg(&mut screen_fx, p0, p1, view_w, view_h);
                    }
                }
            } else if soft_blank {
                if self.power_on && !perf_paused && self.soft_reset_t < 0.24 {
                    let beam_v = -0.35 + (self.soft_reset_t / 0.24) * 0.70;
                    for s in 0..segs {
                        let u0 = -0.92 + (s as f32 / segs as f32) * 1.84;
                        let u1 = -0.92 + ((s + 1) as f32 / segs as f32) * 1.84;
                        let mut p0 = dome_pt(u0, beam_v);
                        let mut p1 = dome_pt(u1, beam_v);
                        p0.z += 0.006;
                        p1.z += 0.006;
                        self.push_seg(&mut screen_fx, p0, p1, view_w, view_h);
                    }
                }
            } else if takeover_fuzz_active {
                let env = (1.0 - self.takeover_fuzz_t * 0.7).clamp(0.25, 1.0);
                let frame_seed = (self.takeover_fuzz_t * 160.0) as u32 + 53;
                self.push_crt_static_burst(&mut screen_fx, self.takeover_fuzz_t, env, frame_seed, 32.0, 3, &dome_pt, view_w, view_h);
            } else if media_fuzz_active {
                let env = (1.0 - self.media_fuzz_t).clamp(0.15, 1.0);
                let frame_seed = (self.media_fuzz_t * 140.0) as u32 + 19;
                self.push_crt_static_burst(&mut screen_fx, self.media_fuzz_t, env, frame_seed, 28.0, 2, &dome_pt, view_w, view_h);
            } else if snake_showing {
                let draw_dome_rect = |dst: &mut String, au0: f32, au1: f32, av0: f32, av1: f32, dashed: bool| {
                    for s in 0..segs {
                        if dashed && s % 2 == 1 {
                            continue;
                        }
                        let u0 = au0 + (s as f32 / segs as f32) * (au1 - au0);
                        let u1 = au0 + ((s + 1) as f32 / segs as f32) * (au1 - au0);
                        for vv in [av0, av1] {
                            let mut p0 = dome_pt(u0, vv);
                            let mut p1 = dome_pt(u1, vv);
                            p0.z += 0.004;
                            p1.z += 0.004;
                            self.push_seg(dst, p0, p1, view_w, view_h);
                        }
                        let v0 = av0 + (s as f32 / segs as f32) * (av1 - av0);
                        let v1 = av0 + ((s + 1) as f32 / segs as f32) * (av1 - av0);
                        for uu in [au0, au1] {
                            let mut p0 = dome_pt(uu, v0);
                            let mut p1 = dome_pt(uu, v1);
                            p0.z += 0.004;
                            p1.z += 0.004;
                            self.push_seg(dst, p0, p1, view_w, view_h);
                        }
                    }
                };
                let draw_dome_fruit = |dst: &mut String, fu0: f32, fu1: f32, fvb: f32, fvt: f32| {
                    let fmu = 0.5 * (fu0 + fu1);
                    let fmv = 0.5 * (fvb + fvt);
                    let mut pts = [
                        dome_pt(fmu, fvt),
                        dome_pt(fu1, fmv),
                        dome_pt(fmu, fvb),
                        dome_pt(fu0, fmv),
                    ];
                    for p in &mut pts {
                        p.z += 0.006;
                    }
                    self.push_loop(dst, &pts, view_w, view_h);
                    let mut ch0 = dome_pt(fmu, fvb);
                    let mut ch1 = dome_pt(fmu, fvt);
                    let mut cv0 = dome_pt(fu0, fmv);
                    let mut cv1 = dome_pt(fu1, fmv);
                    ch0.z += 0.006;
                    ch1.z += 0.006;
                    cv0.z += 0.006;
                    cv1.z += 0.006;
                    self.push_seg(dst, ch0, ch1, view_w, view_h);
                    self.push_seg(dst, cv0, cv1, view_w, view_h);
                };

                match self.snake.screen {
                    SnakeScreen::MainMenu => {
                        draw_dome_rect(&mut scr, -0.88, 0.88, -0.86, 0.84, false);
                        for rv in [0.46_f32, -0.56] {
                            for s in 0..segs {
                                let u0 = -0.82 + (s as f32 / segs as f32) * 1.64;
                                let u1 = -0.82 + ((s + 1) as f32 / segs as f32) * 1.64;
                                let mut p0 = dome_pt(u0, rv);
                                let mut p1 = dome_pt(u1, rv);
                                p0.z += 0.003;
                                p1.z += 0.003;
                                self.push_seg(&mut ctrl, p0, p1, view_w, view_h);
                            }
                        }

                        self.push_dome_terminal_line(&mut screen_fx, "VECTOR SNAKE", -0.57, 0.65, 0.125, 0.72, &dome_pt, view_w, view_h);

                        // Decorative mini snake chasing pulsing fruit emblem
                        for seg_i in 0..5 {
                            let su0 = -0.44 + seg_i as f32 * 0.12;
                            let su1 = su0 + 0.095;
                            let is_head = seg_i == 4;
                            let dst = if is_head { &mut screen_fx } else { &mut screen_text };
                            let mut cpts = [
                                dome_pt(su0, 0.36),
                                dome_pt(su1, 0.36),
                                dome_pt(su1, 0.24),
                                dome_pt(su0, 0.24),
                            ];
                            for p in &mut cpts {
                                p.z += 0.005;
                            }
                            self.push_loop(dst, &cpts, view_w, view_h);
                            if !is_head {
                                self.push_seg(dst, cpts[0], cpts[2], view_w, view_h);
                            }
                        }
                        let pulse = 0.020 * (self.phosphor_phase * 2.0 * PI * 14.0).sin().abs();
                        draw_dome_fruit(&mut screen_err, 0.25 + pulse, 0.39 - pulse, 0.23 + pulse, 0.37 - pulse);

                        let hi_line = format!("HI-SCORE: {:03}", self.snake.high_score.min(999));
                        self.push_dome_terminal_line(&mut screen_text, &hi_line, -0.32, 0.06, 0.068, 0.70, &dome_pt, view_w, view_h);

                        for (idx, lbl) in ["START GAME", "OPTIONS / CHEATS"].iter().enumerate() {
                            let sel = self.snake.menu_cursor == idx;
                            let line = format!("{} {}", if sel { ">" } else { " " }, lbl);
                            let dst = if sel { &mut screen_fx } else { &mut screen_text };
                            let v = -0.18 - idx as f32 * 0.18;
                            self.push_dome_terminal_line(dst, &line, -0.58, v, 0.084, 0.80, &dome_pt, view_w, view_h);
                        }

                        self.push_dome_terminal_line(
                            &mut screen_text,
                            "A/ENTER:SELECT   SLAP:EXIT",
                            -0.80,
                            -0.70,
                            0.052,
                            0.84,
                            &dome_pt,
                            view_w,
                            view_h,
                        );
                    }
                    SnakeScreen::Options => {
                        draw_dome_rect(&mut scr, -0.88, 0.88, -0.86, 0.84, false);
                        self.push_dome_terminal_line(&mut screen_fx, "OPTIONS / CHEATS", -0.58, 0.73, 0.078, 0.78, &dome_pt, view_w, view_h);
                        for s in 0..segs {
                            let u0 = -0.82 + (s as f32 / segs as f32) * 1.64;
                            let u1 = -0.82 + ((s + 1) as f32 / segs as f32) * 1.64;
                            let mut p0 = dome_pt(u0, 0.62);
                            let mut p1 = dome_pt(u1, 0.62);
                            p0.z += 0.004;
                            p1.z += 0.004;
                            self.push_seg(&mut scr, p0, p1, view_w, view_h);
                        }

                        let rows = [
                            format!("WALL WRAP: {}", if self.snake.wall_wrap { "ON" } else { "OFF" }),
                            format!("FRUITS:    {}", self.snake.fruit_count),
                            format!("KEY UP:    {}", self.snake.key_display(0)),
                            format!("KEY DOWN:  {}", self.snake.key_display(1)),
                            format!("KEY LEFT:  {}", self.snake.key_display(2)),
                            format!("KEY RIGHT: {}", self.snake.key_display(3)),
                            "RESET KEYBINDS".to_string(),
                            "BACK TO MENU".to_string(),
                        ];
                        for (idx, txt) in rows.iter().enumerate() {
                            let sel = self.snake.options_cursor == idx;
                            let awaiting_this = idx >= 2 && idx <= 5 && self.snake.rebinding_slot == Some(idx - 2);
                            let line = format!("{} {}", if sel { ">" } else { " " }, txt);
                            let dst = if awaiting_this {
                                &mut screen_err
                            } else if sel {
                                &mut screen_fx
                            } else {
                                &mut screen_text
                            };
                            let v = 0.49 - idx as f32 * 0.145;
                            self.push_dome_terminal_line(dst, &line, -0.82, v, 0.062, 0.84, &dome_pt, view_w, view_h);
                        }

                        if self.snake.rebinding_slot.is_some() {
                            self.push_dome_terminal_line(
                                &mut screen_err,
                                "PRESS ANY KEY... ESC:CANCEL",
                                -0.82,
                                -0.74,
                                0.048,
                                0.84,
                                &dome_pt,
                                view_w,
                                view_h,
                            );
                        } else {
                            self.push_dome_terminal_line(
                                &mut screen_text,
                                "A/ENTER:EDIT   B/ESC:BACK",
                                -0.80,
                                -0.74,
                                0.048,
                                0.84,
                                &dome_pt,
                                view_w,
                                view_h,
                            );
                        }
                    }
                    SnakeScreen::Playing => {
                        let hud = if self.snake.wall_wrap {
                            format!("SNAKE SCR:{:03} HI:{:03} [W]", self.snake.score.min(999), self.snake.high_score.min(999))
                        } else {
                            format!("SNAKE SCR:{:03} HI:{:03}", self.snake.score.min(999), self.snake.high_score.min(999))
                        };
                        self.push_dome_terminal_line(&mut screen_text, &hud, -0.88, 0.77, 0.070, 0.88, &dome_pt, view_w, view_h);

                        let (au0, au1, av0, av1) = (-0.88_f32, 0.88_f32, -0.86_f32, 0.62_f32);
                        draw_dome_rect(&mut scr, au0, au1, av0, av1, self.snake.wall_wrap);

                        let cell_w = (au1 - au0) / SnakeGame::COLS as f32;
                        let cell_h = (av1 - av0) / SnakeGame::ROWS as f32;
                        let cell_uv = |gx: i32, gy: i32, pad: f32| -> (f32, f32, f32, f32) {
                            let cu0 = au0 + gx as f32 * cell_w + cell_w * pad;
                            let cu1 = au0 + (gx + 1) as f32 * cell_w - cell_w * pad;
                            let cv_t = av1 - gy as f32 * cell_h - cell_h * pad;
                            let cv_b = av1 - (gy + 1) as f32 * cell_h + cell_h * pad;
                            (cu0, cu1, cv_b, cv_t)
                        };

                        // Pulsing crimson phosphor diamonds for all active fruits
                        let pulse = 0.22 + 0.08 * (self.phosphor_phase * 2.0 * PI * 14.0).sin().abs();
                        for &(fx, fy) in &self.snake.foods {
                            let (fu0, fu1, fvb, fvt) = cell_uv(fx, fy, pulse);
                            draw_dome_fruit(&mut screen_err, fu0, fu1, fvb, fvt);
                        }

                        // Snake segments (head brighter in screen_fx, body crisp in screen_text)
                        for (si, &(gx, gy)) in self.snake.cells.iter().enumerate() {
                            let is_head = si == 0;
                            let pad = if is_head { 0.10 } else { 0.17 };
                            let (cu0, cu1, cvb, cvt) = cell_uv(gx, gy, pad);
                            let dst = if is_head { &mut screen_fx } else { &mut screen_text };
                            let mut cpts = [
                                dome_pt(cu0, cvt),
                                dome_pt(cu1, cvt),
                                dome_pt(cu1, cvb),
                                dome_pt(cu0, cvb),
                            ];
                            for p in &mut cpts {
                                p.z += 0.005;
                            }
                            self.push_loop(dst, &cpts, view_w, view_h);
                            if is_head {
                                let mu = 0.5 * (cu0 + cu1);
                                let mv = 0.5 * (cvb + cvt);
                                let mut eye_pts = [
                                    dome_pt(mu, cvt - (cvt - cvb) * 0.24),
                                    dome_pt(cu1 - (cu1 - cu0) * 0.24, mv),
                                    dome_pt(mu, cvb + (cvt - cvb) * 0.24),
                                    dome_pt(cu0 + (cu1 - cu0) * 0.24, mv),
                                ];
                                for p in &mut eye_pts {
                                    p.z += 0.006;
                                }
                                self.push_loop(&mut screen_fx, &eye_pts, view_w, view_h);
                            } else {
                                self.push_seg(dst, cpts[0], cpts[2], view_w, view_h);
                            }
                        }

                        if self.snake.game_over {
                            self.push_dome_terminal_line(&mut screen_err, "GAME OVER", -0.46, 0.12, 0.11, 0.72, &dome_pt, view_w, view_h);
                            self.push_dome_terminal_line(&mut screen_fx, "A/SPACE:RETRY", -0.56, -0.10, 0.074, 0.75, &dome_pt, view_w, view_h);
                            self.push_dome_terminal_line(&mut screen_text, "B/ESC:MENU", -0.46, -0.28, 0.068, 0.72, &dome_pt, view_w, view_h);
                        } else if self.snake.paused {
                            self.push_dome_terminal_line(&mut screen_fx, "PAUSED", -0.30, 0.08, 0.11, 0.65, &dome_pt, view_w, view_h);
                            self.push_dome_terminal_line(&mut screen_text, "A:RESUME  B/ESC:MENU", -0.72, -0.14, 0.064, 0.80, &dome_pt, view_w, view_h);
                        }
                    }
                }
            } else if !fuzz_blank && !video_showing {
                if let Some((l1, l2, l3)) = self.terminal_lines() {
                    let mut budget = (self.term_type_elapsed / 0.018).floor().max(0.0) as usize;
                    fn take_prefix(s: &str, count: usize) -> &str {
                        s.char_indices().nth(count).map_or(s, |(idx, _)| &s[..idx])
                    }
                    let s1 = take_prefix(&l1, budget);
                    budget = budget.saturating_sub(s1.chars().count());
                    let s2 = take_prefix(&l2, budget);
                    budget = budget.saturating_sub(s2.chars().count());
                    let s3 = take_prefix(&l3, budget);

                    let text_dst = if acquiring { &mut screen_fx } else { &mut screen_text };
                    let u_left = -0.86;
                    let max_r = 0.86;
                    let ch_h = 0.070;
                    if !s1.is_empty() {
                        self.push_dome_terminal_line(text_dst, s1, u_left, 0.74, ch_h, max_r, &dome_pt, view_w, view_h);
                    }
                    if !s2.is_empty() {
                        self.push_dome_terminal_line(text_dst, s2, u_left, 0.60, ch_h, max_r, &dome_pt, view_w, view_h);
                    }
                    if !s3.is_empty() {
                        self.push_dome_terminal_line(text_dst, s3, u_left, 0.46, ch_h, max_r, &dome_pt, view_w, view_h);
                    }
                }

                // Buffer-detect vector throbber: strictly visible while probing/acquiring (never while CARRIER LOCKED LIVE)
                if self.power_on
                    && !perf_paused
                    && (acquiring || (!self.live_streaming && !self.live_dcd_armed && self.buf_ms > 0))
                {
                    let spin_idx = ((self.phosphor_phase * 120.0) as usize) % 4;
                    let spin_ch = ['|', '/', '-', '\\'][spin_idx];
                    let throb_txt = format!("{} DETECTING BUFFER...", spin_ch);
                    self.push_dome_terminal_line(&mut screen_text, &throb_txt, -0.73, 0.27, 0.064, 0.86, &dome_pt, view_w, view_h);

                    // Segmented rotating vector ring next to DETECTING BUFFER...
                    let cu = -0.82_f32;
                    let cv = 0.27_f32;
                    let r_u = 0.044_f32;
                    let r_v = 0.056_f32;
                    let base_a = self.phosphor_phase * 24.0 * PI;
                    for seg_k in 0..4 {
                        let a0 = base_a + (seg_k as f32 / 6.0) * 2.0 * PI;
                        let a1 = a0 + 0.55;
                        let mut p0 = dome_pt(cu + a0.cos() * r_u, cv + a0.sin() * r_v);
                        let mut p1 = dome_pt(cu + a1.cos() * r_u, cv + a1.sin() * r_v);
                        p0.z += 0.005;
                        p1.z += 0.005;
                        self.push_seg(&mut screen_text, p0, p1, view_w, view_h);
                    }
                }
            }

            if self.power_on && !perf_paused && !bsod_active && self.slap_t >= 0.28 && self.slap_t < 0.72 {
                let fuzz_env = if self.slap_t < 0.52 {
                    1.0
                } else {
                    1.0 - (self.slap_t - 0.52) / 0.20
                };
                let frame_seed = (self.slap_t * 72.0) as u32 + 1;
                self.push_crt_static_burst(&mut screen_fx, self.slap_t, fuzz_env, frame_seed, 34.0, 3, &dome_pt, view_w, view_h);

                // Barely readable jittered crimson "ERROR" / "ERR: SYNC LOST" flickering inside the slap fuzz
                if self.slap_t >= 0.34 && self.slap_t < 0.66 && frame_seed % 3 != 0 {
                    let jit_u = (Self::hash01(frame_seed.wrapping_add(41)) - 0.5) * 0.14;
                    let jit_v = (Self::hash01(frame_seed.wrapping_add(59)) - 0.5) * 0.18;
                    let err_txt = if frame_seed % 2 == 0 { "ERROR" } else { "ERR: SYNC LOST" };
                    self.push_dome_terminal_line(
                        &mut screen_err,
                        err_txt,
                        (-0.34 + jit_u).clamp(-0.85, 0.25),
                        (0.04 + jit_v).clamp(-0.55, 0.55),
                        0.11,
                        0.85,
                        &dome_pt,
                        view_w,
                        view_h,
                    );
                }
            }

            if acquiring {
                if self.acquire_t < 0.75 {
                    let sweep_u = self.acquire_t / 0.75;
                    let v_sw = (0.85 - sweep_u * 1.70).clamp(-0.92, 0.92);
                    for s in 0..segs {
                        let u0 = -0.92 + (s as f32 / segs as f32) * 1.84;
                        let u1 = -0.92 + ((s + 1) as f32 / segs as f32) * 1.84;
                        let mut p0 = dome_pt(u0, v_sw);
                        let mut p1 = dome_pt(u1, v_sw);
                        p0.z += 0.005;
                        p1.z += 0.005;
                        self.push_seg(&mut screen_fx, p0, p1, view_w, view_h);

                        let v_tr = (v_sw + 0.06).min(0.92);
                        let mut t0 = dome_pt(u0, v_tr);
                        let mut t1 = dome_pt(u1, v_tr);
                        t0.z += 0.004;
                        t1.z += 0.004;
                        self.push_seg(&mut screen_fx, t0, t1, view_w, view_h);
                    }
                } else {
                    // Brief carrier-lock corner reticle brackets before settling to live signal
                    for (su, sv) in [(-1.0_f32, 1.0_f32), (1.0, 1.0), (1.0, -1.0), (-1.0, -1.0)] {
                        let cu = su * 0.76;
                        let cv = sv * 0.64;
                        let mut pc = dome_pt(cu, cv);
                        let mut px = dome_pt(cu - su * 0.16, cv);
                        let mut py = dome_pt(cu, cv - sv * 0.16);
                        pc.z += 0.005;
                        px.z += 0.005;
                        py.z += 0.005;
                        self.push_seg(&mut screen_fx, pc, px, view_w, view_h);
                        self.push_seg(&mut screen_fx, pc, py, view_w, view_h);
                    }
                }
            }
        }

        let gc_z = glass_corners[0].z;
        let scr_mid = Vec3::new(0.0, 0.5 * (sy_top + sy_bot), gc_z);
        let (scr_cx, scr_cy, _) = self.project(scr_mid, view_w, view_h);
        let cz_fwd = (Self::CAM_DIST - gc_z).max(Self::NEAR_PLANE);
        let (flx, fty) = self.project_cam(-sx, sy_top - self.cam_pan_y, cz_fwd, view_w, view_h);
        let (frx, fby) = self.project_cam(sx, sy_bot - self.cam_pan_y, cz_fwd, view_w, view_h);
        let base_w = ((frx - flx) - 3.0).max(0.0);
        let base_h = ((fby - fty) - 3.0).max(0.0);
        let scr_cos = self.yaw.cos().max(0.0);
        let scr_w = base_w * scr_cos;
        let scr_h = base_h;

        // =========================================================================
        // WIDER SLIM DUAL-MEDIA COMBO DECK WIREFRAME (Ray-chopped against CRT)
        // =========================================================================
        let cd_x0 = dx0 + 0.07;
        let cd_x1 = dx1 - 0.07;
        let cd_y0 = dy_bot + 0.075;
        let cd_y1 = dy_bot + 0.100;

        let df_bev_t = Vec3::new(dx0 + bv, dy_top, dzf);
        let df_top_r = Vec3::new(dx1, dy_top, dzf);
        let df_bot_r = Vec3::new(dx1, dy_bot, dzf);
        let df_bot_l = Vec3::new(dx0, dy_bot, dzf);
        let df_bev_l = Vec3::new(dx0, dy_top - bv, dzf);

        let db_bev_t = Vec3::new(dx0 + bv, dy_top, dzb);
        let db_top_r = Vec3::new(dx1, dy_top, dzb);
        let db_bot_l = Vec3::new(dx0, dy_bot, dzb);
        let db_bev_l = Vec3::new(dx0, dy_top - bv, dzb);

        if deck_front_vis || deck_top_vis {
            self.push_seg_clipped_by_crt(&mut cab, df_bev_t, df_top_r, cam_w, view_w, view_h);
            self.push_seg_clipped_by_crt(&mut spec, df_bev_t, df_top_r, cam_w, view_w, view_h);
        }
        if deck_front_vis || deck_bot_vis {
            self.push_seg_clipped_by_crt(&mut cab, df_bot_r, df_bot_l, cam_w, view_w, view_h);
        }
        if deck_front_vis || deck_left_vis {
            self.push_seg_clipped_by_crt(&mut cab, df_bot_l, df_bev_l, cam_w, view_w, view_h);
        }
        if deck_front_vis || deck_bevel_vis {
            self.push_seg_clipped_by_crt(&mut cab, df_bev_l, df_bev_t, cam_w, view_w, view_h);
        }
        if deck_top_vis {
            self.push_seg_clipped_by_crt(&mut cab, df_top_r, db_top_r, cam_w, view_w, view_h);
        }
        if deck_top_vis || deck_bevel_vis {
            self.push_seg_clipped_by_crt(&mut cab, df_bev_t, db_bev_t, cam_w, view_w, view_h);
            self.push_seg_clipped_by_crt(&mut spec, df_bev_t, db_bev_t, cam_w, view_w, view_h);
        }
        if deck_bevel_vis || deck_left_vis {
            self.push_seg_clipped_by_crt(&mut cab, df_bev_l, db_bev_l, cam_w, view_w, view_h);
        }
        if deck_top_vis || deck_back_vis {
            self.push_seg_clipped_by_crt(&mut cab, db_bev_t, db_top_r, cam_w, view_w, view_h);
        }
        if deck_left_vis || deck_bot_vis {
            self.push_seg_clipped_by_crt(&mut cab, df_bot_l, db_bot_l, cam_w, view_w, view_h);
        }
        if deck_left_vis || deck_back_vis {
            self.push_seg_clipped_by_crt(&mut cab, db_bev_l, db_bot_l, cam_w, view_w, view_h);
        }
        if deck_bevel_vis || deck_back_vis {
            self.push_seg_clipped_by_crt(&mut cab, db_bev_l, db_bev_t, cam_w, view_w, view_h);
        }

        // Slim Front Optical Slot-Loader & Large 32-Step Disc (replaces tray)
        let cd_bezel = [
            Vec3::new(cd_x0, cd_y1, dzf),
            Vec3::new(cd_x1, cd_y1, dzf),
            Vec3::new(cd_x1, cd_y0, dzf),
            Vec3::new(cd_x0, cd_y0, dzf),
        ];
        if deck_front_vis {
            // Readable ROT13 serial hash on shoebox front fascia above CD slot:
            // "R13:ERRYL-AVPR-IVQRB" -> ROT13("REELY NICE VIDEO")
            self.push_plane_vector_text(
                &mut engravings,
                "R13:ERRYL-AVPR-IVQRB",
                Vec3::new(dx0 + 0.11, dy_bot + 0.138, dzf),
                Vec3::new(1.0, 0.0, 0.0),
                Vec3::new(0.0, 1.0, 0.0),
                0.020,
                0.032,
                true,
                cam_w,
                view_w,
                view_h,
            );
            self.push_loop_clipped_by_crt(&mut ctrl, &cd_bezel, cam_w, view_w, view_h);
            let cd_ym = 0.5 * (cd_y0 + cd_y1);
            self.push_seg_clipped_by_crt(
                &mut engravings,
                Vec3::new(cd_x0 + 0.02, cd_ym, dzf),
                Vec3::new(cd_x1 - 0.02, cd_ym, dzf),
                cam_w,
                view_w,
                view_h,
            );

            if self.cd_tray_slide > 0.02 {
                let disc_cx = 0.5 * (cd_x0 + cd_x1);
                let disc_r = 0.255_f32;
                let disc_cz = dzf - disc_r + (disc_r * 1.65) * self.cd_tray_slide;
                // Outer 32-step optical disc rim + polycarbonate clamping ring + spindle hole
                self.push_ring_clipped_front_z(&mut accent, disc_cx, cd_ym, disc_cz, disc_r, 32, dzf, cam_w, view_w, view_h);
                self.push_ring_clipped_front_z(&mut ctrl, disc_cx, cd_ym, disc_cz, 0.088, 20, dzf, cam_w, view_w, view_h);
                self.push_ring_clipped_front_z(&mut ctrl, disc_cx, cd_ym, disc_cz, 0.042, 16, dzf, cam_w, view_w, view_h);
            }
        }

        let well_pts = [
            Vec3::new(well_x0, dy_top + 0.002, well_z0),
            Vec3::new(well_x1, dy_top + 0.002, well_z0),
            Vec3::new(well_x1, dy_top + 0.002, well_z1),
            Vec3::new(well_x0, dy_top + 0.002, well_z1),
        ];
        if deck_top_vis {
            self.push_loop_clipped_by_crt(&mut ctrl, &well_pts, cam_w, view_w, view_h);

            // Real 16 mm deep sunken 3D cassette well + two drive spindles (visible when lid opens, culled when closed)
            if well_open {
                let well_occluded = |p: Vec3| -> bool {
                    if Self::point_occluded_by_crt(cam_w, p) {
                        return true;
                    }
                    if p.y >= dy_top - 1e-4 {
                        return false;
                    }
                    let denom = p.y - cam_w.y;
                    if denom.abs() < 1e-5 || cam_w.y <= dy_top {
                        return true;
                    }
                    let t = (dy_top - cam_w.y) / denom;
                    if t <= 0.0 || t > 1.001 {
                        return true;
                    }
                    let xm = cam_w.x + (p.x - cam_w.x) * t;
                    let zm = cam_w.z + (p.z - cam_w.z) * t;
                    !(xm >= well_x0 - 0.002
                        && xm <= well_x1 + 0.002
                        && zm >= well_z0 - 0.002
                        && zm <= well_z1 + 0.002)
                };

                let well_walls = [
                    // Rear inner wall (+Z)
                    (
                        [
                            Vec3::new(well_x0, dy_top, well_z0),
                            Vec3::new(well_x0, well_y_bot, well_z0),
                            Vec3::new(well_x1, well_y_bot, well_z0),
                            Vec3::new(well_x1, dy_top, well_z0),
                        ],
                        light_cfg.shade_top_overhang,
                    ),
                    // Front inner wall (-Z)
                    (
                        [
                            Vec3::new(well_x1, dy_top, well_z1),
                            Vec3::new(well_x1, well_y_bot, well_z1),
                            Vec3::new(well_x0, well_y_bot, well_z1),
                            Vec3::new(well_x0, dy_top, well_z1),
                        ],
                        true,
                    ),
                    // Left inner wall (+X)
                    (
                        [
                            Vec3::new(well_x0, dy_top, well_z1),
                            Vec3::new(well_x0, well_y_bot, well_z1),
                            Vec3::new(well_x0, well_y_bot, well_z0),
                            Vec3::new(well_x0, dy_top, well_z0),
                        ],
                        light_cfg.shade_left_inner,
                    ),
                    // Right inner wall (-X)
                    (
                        [
                            Vec3::new(well_x1, dy_top, well_z0),
                            Vec3::new(well_x1, well_y_bot, well_z0),
                            Vec3::new(well_x1, well_y_bot, well_z1),
                            Vec3::new(well_x1, dy_top, well_z1),
                        ],
                        light_cfg.shade_right_inner,
                    ),
                ];

                for (wall, shade_wall) in well_walls {
                    if self.eval_face(&wall).is_some() {
                        // Left vertical corner + bottom edge + right vertical corner
                        self.push_seg_clipped_with(&mut cab, wall[0], wall[1], well_occluded, view_w, view_h);
                        self.push_seg_clipped_with(&mut cab, wall[1], wall[2], well_occluded, view_w, view_h);
                        self.push_seg_clipped_with(&mut cab, wall[2], wall[3], well_occluded, view_w, view_h);
                        if shade_wall {
                            self.push_quad_parallel_shade_with(
                                &mut hatch_lines,
                                &wall,
                                Some(0.022),
                                Some(well_occluded),
                                view_w,
                                view_h,
                            );
                        }
                    }
                }

                // Cavity floor outline & narrow rear shadow band
                let floor_pts = [
                    Vec3::new(well_x0, well_y_bot, well_z0),
                    Vec3::new(well_x1, well_y_bot, well_z0),
                    Vec3::new(well_x1, well_y_bot, well_z1),
                    Vec3::new(well_x0, well_y_bot, well_z1),
                ];
                for i in 0..4 {
                    self.push_seg_clipped_with(
                        &mut engravings,
                        floor_pts[i],
                        floor_pts[(i + 1) % 4],
                        well_occluded,
                        view_w,
                        view_h,
                    );
                }
                if light_cfg.shade_top_overhang {
                    let floor_band = [
                        Vec3::new(well_x0, well_y_bot, well_z0),
                        Vec3::new(well_x0, well_y_bot, well_z0 + (well_z1 - well_z0) * 0.34),
                        Vec3::new(well_x1, well_y_bot, well_z0 + (well_z1 - well_z0) * 0.34),
                        Vec3::new(well_x1, well_y_bot, well_z0),
                    ];
                    self.push_quad_parallel_shade_with(
                        &mut hatch_lines,
                        &floor_band,
                        Some(0.024),
                        Some(well_occluded),
                        view_w,
                        view_h,
                    );
                }

                // Two minimal vector tape-drive spindle hubs on the 16 mm sunken cavity floor
                let spindle_z = 0.5 * (well_z0 + well_z1);
                let sp_y = well_y_bot + 0.002;
                for sp_x in [well_x0 + 0.165, well_x1 - 0.165] {
                    let r_out = 0.042_f32;
                    let r_in = 0.017_f32;
                    for k in 0..12 {
                        let a0 = (k as f32 / 12.0) * 2.0 * PI;
                        let a1 = ((k + 1) as f32 / 12.0) * 2.0 * PI;
                        self.push_seg_clipped_with(
                            &mut engravings,
                            Vec3::new(sp_x + a0.cos() * r_out, sp_y, spindle_z + a0.sin() * r_out),
                            Vec3::new(sp_x + a1.cos() * r_out, sp_y, spindle_z + a1.sin() * r_out),
                            well_occluded,
                            view_w,
                            view_h,
                        );
                    }
                    for k in 0..8 {
                        let a0 = (k as f32 / 8.0) * 2.0 * PI;
                        let a1 = ((k + 1) as f32 / 8.0) * 2.0 * PI;
                        self.push_seg_clipped_with(
                            &mut ctrl,
                            Vec3::new(sp_x + a0.cos() * r_in, sp_y, spindle_z + a0.sin() * r_in),
                            Vec3::new(sp_x + a1.cos() * r_in, sp_y, spindle_z + a1.sin() * r_in),
                            well_occluded,
                            view_w,
                            view_h,
                        );
                    }
                    for k in 0..3 {
                        let a = (k as f32 / 3.0) * 2.0 * PI;
                        self.push_seg_clipped_with(
                            &mut ctrl,
                            Vec3::new(sp_x + a.cos() * r_in, sp_y, spindle_z + a.sin() * r_in),
                            Vec3::new(sp_x + a.cos() * 0.028, sp_y, spindle_z + a.sin() * 0.028),
                            well_occluded,
                            view_w,
                            view_h,
                        );
                    }
                }
            }

            let y_h = dy_top + 0.006;
            let z_h = well_z0;
            let theta = self.flap_angle_deg.to_radians();
            let door_len = well_z1 - well_z0;
            let hinge_pt = |x: f32, s: f32, n: f32| -> Vec3 {
                Vec3::new(
                    x,
                    y_h + s * theta.sin() + n * theta.cos(),
                    z_h + s * theta.cos() - n * theta.sin(),
                )
            };

            let door_pts = [
                hinge_pt(well_x0 + 0.02, 0.0, 0.0),
                hinge_pt(well_x1 - 0.02, 0.0, 0.0),
                hinge_pt(well_x1 - 0.02, door_len, 0.0),
                hinge_pt(well_x0 + 0.02, door_len, 0.0),
            ];
            self.push_loop_clipped_by_crt(&mut ctrl, &door_pts, cam_w, view_w, view_h);

            // 3D Thick Cassette Shell (phantom drop-in / eject pop on takeover, or real deck hinge insertion)
            let phantom_dropping = self.snake_boot_active && self.snake_boot_t < 0.44;
            let phantom_ejecting = self.phantom_eject_t < 0.58;
            let show_phantom = (phantom_dropping || phantom_ejecting) && self.flap_angle_deg > 3.0;
            let show_real_cassette = !self.phantom_tape_loaded && !phantom_ejecting && self.flap_angle_deg > 3.0;
            if show_phantom || show_real_cassette {
                let (slide_dist, y_lift, is_phantom) = if show_phantom {
                    let lift = if phantom_dropping {
                        let drop_u = 1.0 - ((self.snake_boot_t - 0.08) / 0.34).clamp(0.0, 1.0);
                        drop_u * drop_u * 0.44
                    } else {
                        let pop_u = (self.phantom_eject_t / 0.55).clamp(0.0, 1.0);
                        let inv = 1.0 - pop_u;
                        (1.0 - inv * inv) * 0.42
                    };
                    (0.0, lift, true)
                } else {
                    (0.24 * self.cartridge_insert, 0.0, false)
                };
                let cass_pt = |x: f32, s: f32, n: f32| -> Vec3 {
                    if is_phantom {
                        let ph_theta = theta * 0.25 + (y_lift / 0.44).clamp(0.0, 1.0) * 0.18;
                        Vec3::new(
                            x,
                            dy_top - 0.008 + y_lift + s * ph_theta.sin() + n * ph_theta.cos(),
                            well_z0 + s * ph_theta.cos() - n * ph_theta.sin(),
                        )
                    } else {
                        hinge_pt(x, s, n)
                    }
                };
                let s0 = 0.06 + slide_dist;
                let s1 = door_len - 0.04 + slide_dist;
                let n_top = -0.010_f32;
                let n_bot = -0.048_f32;
                let cx_l = well_x0 + 0.06;
                let cx_r = well_x1 - 0.06;

                let cart_top = [
                    cass_pt(cx_l, s0, n_top),
                    cass_pt(cx_r, s0, n_top),
                    cass_pt(cx_r, s1, n_top),
                    cass_pt(cx_l, s1, n_top),
                ];
                let cart_bot = [
                    cass_pt(cx_l, s0, n_bot),
                    cass_pt(cx_r, s0, n_bot),
                    cass_pt(cx_r, s1, n_bot),
                    cass_pt(cx_l, s1, n_bot),
                ];
                let (body_buf, reel_buf) = if is_phantom {
                    (&mut phantom_tape_wire, &mut phantom_tape_detail)
                } else {
                    (&mut ctrl, &mut accent)
                };
                self.push_loop_clipped_by_crt(body_buf, &cart_top, cam_w, view_w, view_h);
                self.push_loop_clipped_by_crt(body_buf, &cart_bot, cam_w, view_w, view_h);
                for ci in 0..4 {
                    self.push_seg_clipped_by_crt(body_buf, cart_top[ci], cart_bot[ci], cam_w, view_w, view_h);
                }

                // Recessed top label window + raised front tape-head bridge strip
                let label_pts = [
                    cass_pt(cx_l + 0.04, s0 + 0.05, n_top),
                    cass_pt(cx_r - 0.04, s0 + 0.05, n_top),
                    cass_pt(cx_r - 0.04, s1 - 0.08, n_top),
                    cass_pt(cx_l + 0.04, s1 - 0.08, n_top),
                ];
                self.push_loop_clipped_by_crt(
                    if is_phantom { reel_buf } else { &mut engravings },
                    &label_pts,
                    cam_w,
                    view_w,
                    view_h,
                );
                if is_phantom {
                    // Exclusive neon cyber-stripes across the Snake phantom label
                    let lx0 = cx_l + 0.06;
                    let lx1 = cx_r - 0.06;
                    for &k in &[0.32_f32, 0.56_f32] {
                        let zs = s0 + 0.06 + (s1 - s0 - 0.16) * k;
                        self.push_seg_clipped_by_crt(
                            reel_buf,
                            cass_pt(lx0, zs, n_top),
                            cass_pt(lx1, zs + 0.03, n_top),
                            cam_w,
                            view_w,
                            view_h,
                        );
                    }
                }

                let bridge_pts = [
                    cass_pt(cx_l + 0.08, s1 - 0.05, n_top + 0.004),
                    cass_pt(cx_r - 0.08, s1 - 0.05, n_top + 0.004),
                    cass_pt(cx_r - 0.08, s1, n_top + 0.004),
                    cass_pt(cx_l + 0.08, s1, n_top + 0.004),
                ];
                self.push_loop_clipped_by_crt(body_buf, &bridge_pts, cam_w, view_w, view_h);

                // Two 8-sided circular tape reels + inner spindle hubs along the cassette plane
                let s_mid = 0.5 * (s0 + s1);
                for hx in [cx_l + 0.14, cx_r - 0.14] {
                    let mut outer_reel = Vec::with_capacity(8);
                    let mut inner_hub = Vec::with_capacity(8);
                    for i in 0..8 {
                        let a = (i as f32 / 8.0) * 2.0 * PI;
                        outer_reel.push(cass_pt(hx + a.cos() * 0.044, s_mid + a.sin() * 0.044, n_top));
                        inner_hub.push(cass_pt(hx + a.cos() * 0.016, s_mid + a.sin() * 0.016, n_top));
                    }
                    self.push_loop_clipped_by_crt(reel_buf, &outer_reel, cam_w, view_w, view_h);
                    self.push_loop_clipped_by_crt(body_buf, &inner_hub, cam_w, view_w, view_h);
                }
            } else if self.phantom_tape_loaded && !phantom_ejecting {
                // Closed-door viewing slit: spinning neon green Snake phantom reels visible inside the bay
                let s0 = 0.08_f32;
                let s1 = door_len - 0.06;
                let cx_l = well_x0 + 0.07;
                let cx_r = well_x1 - 0.07;
                let win_pts = [
                    hinge_pt(cx_l + 0.05, s0 + 0.07, -0.002),
                    hinge_pt(cx_r - 0.05, s0 + 0.07, -0.002),
                    hinge_pt(cx_r - 0.05, s1 - 0.08, -0.002),
                    hinge_pt(cx_l + 0.05, s1 - 0.08, -0.002),
                ];
                self.push_loop_clipped_by_crt(&mut phantom_tape_detail, &win_pts, cam_w, view_w, view_h);
                let s_mid = 0.5 * (s0 + s1);
                let spin = self.phosphor_phase * 2.5;
                for hx in [cx_l + 0.135, cx_r - 0.135] {
                    let mut reel_pts = Vec::with_capacity(8);
                    for k in 0..8 {
                        let a = spin + (k as f32 / 8.0) * 2.0 * PI;
                        reel_pts.push(hinge_pt(hx + a.cos() * 0.036, s_mid + a.sin() * 0.036, -0.002));
                    }
                    self.push_loop_clipped_by_crt(&mut phantom_tape_detail, &reel_pts, cam_w, view_w, view_h);
                    self.push_seg_clipped_by_crt(
                        &mut phantom_tape_wire,
                        hinge_pt(hx - spin.cos() * 0.022, s_mid - spin.sin() * 0.022, -0.002),
                        hinge_pt(hx + spin.cos() * 0.022, s_mid + spin.sin() * 0.022, -0.002),
                        cam_w,
                        view_w,
                        view_h,
                    );
                }
            }

            // Spaced top-front piano-key transport buttons (PLY, PAU, EJT) clear of bevel
            let deck_btn_quads = [
                [
                    Vec3::new(dx0 + 0.085, dy_top + 0.001, 0.28),
                    Vec3::new(dx0 + 0.190, dy_top + 0.001, 0.28),
                    Vec3::new(dx0 + 0.190, dy_top + 0.001, 0.45),
                    Vec3::new(dx0 + 0.085, dy_top + 0.001, 0.45),
                ],
                [
                    Vec3::new(dx0 + 0.220, dy_top + 0.001, 0.28),
                    Vec3::new(dx0 + 0.325, dy_top + 0.001, 0.28),
                    Vec3::new(dx0 + 0.325, dy_top + 0.001, 0.45),
                    Vec3::new(dx0 + 0.220, dy_top + 0.001, 0.45),
                ],
                [
                    Vec3::new(dx0 + 0.355, dy_top + 0.001, 0.28),
                    Vec3::new(dx0 + 0.460, dy_top + 0.001, 0.28),
                    Vec3::new(dx0 + 0.460, dy_top + 0.001, 0.45),
                    Vec3::new(dx0 + 0.355, dy_top + 0.001, 0.45),
                ],
            ];
            for (k, lbl) in ["PLY", "PAU", "EJT"].iter().enumerate() {
                self.push_loop_clipped_by_crt(&mut ctrl, &deck_btn_quads[k], cam_w, view_w, view_h);
                push_btn_ripple(&mut btn_ripples, &deck_btn_quads[k], self.btn_ripples[3 + k], true);
                let kx0 = deck_btn_quads[k][0].x;
                self.push_plane_vector_text(
                    &mut engravings,
                    lbl,
                    Vec3::new(kx0 + 0.022, dy_top + 0.002, 0.405),
                    Vec3::new(1.0, 0.0, 0.0),
                    Vec3::new(0.0, 0.0, -1.0),
                    0.015,
                    0.024,
                    true,
                    cam_w,
                    view_w,
                    view_h,
                );
            }

            // Three aligned recessed status indicator slots (PWR, SIG, DCD) flush on deck top-front
            let deck_slots = [
                (dx1 - 0.22, led_pwr_on, 0usize),
                (dx1 - 0.145, led_sig_on, 1usize),
                (dx1 - 0.07, led_dcd_on, 2usize),
            ];
            for (lx, active, idx) in deck_slots {
                let outer = [
                    Vec3::new(lx - 0.022, dy_top + 0.001, 0.34),
                    Vec3::new(lx + 0.022, dy_top + 0.001, 0.34),
                    Vec3::new(lx + 0.022, dy_top + 0.001, 0.39),
                    Vec3::new(lx - 0.022, dy_top + 0.001, 0.39),
                ];
                let recess = [
                    Vec3::new(lx - 0.015, dy_top + 0.001, 0.348),
                    Vec3::new(lx + 0.015, dy_top + 0.001, 0.348),
                    Vec3::new(lx + 0.015, dy_top + 0.001, 0.382),
                    Vec3::new(lx - 0.015, dy_top + 0.001, 0.382),
                ];
                self.push_loop_clipped_by_crt(&mut ctrl, &outer, cam_w, view_w, view_h);
                if !Self::point_occluded_by_crt(cam_w, Vec3::new(lx, dy_top + 0.001, 0.365)) {
                    self.push_quad_filled(&mut faces_shoebox_recess, &outer, view_w, view_h);
                    if active || idx == 0 {
                        let dst = match idx {
                            0 => &mut led_pwr,
                            1 => &mut led_sig,
                            _ => &mut led_dcd,
                        };
                        self.push_quad_filled(dst, &recess, view_w, view_h);
                    }
                }
            }
        }

        // Shoebox left-side vents & recessed 3-port aux cavity (ray-chopped by CRT)
        let aux_ports_z = [0.12_f32, 0.24, 0.36];
        let y_port = -0.715_f32;
        if deck_left_vis {
            let v_top = (dy_top - bv) - 0.035;
            let v_bot = dy_bot + 0.04;
            for v in 0..5 {
                let vy = v_bot + (v as f32 / 4.0) * (v_top - v_bot);
                self.push_seg_clipped_by_crt(
                    &mut engravings,
                    Vec3::new(dx0, vy, -0.44),
                    Vec3::new(dx0, vy, -0.02),
                    cam_w,
                    view_w,
                    view_h,
                );
            }

            // 3D Recessed Aux Bay Cavity (mouth at dx0, backplate inset at dx0 + 0.038)
            let x_in = dx0 + 0.038;
            let bay_y0 = -0.765_f32;
            let bay_y1 = -0.665_f32;
            let bay_z0 = 0.06_f32;
            let bay_z1 = 0.42_f32;
            let bay_mouth = [
                Vec3::new(dx0, bay_y1, bay_z0),
                Vec3::new(dx0, bay_y1, bay_z1),
                Vec3::new(dx0, bay_y0, bay_z1),
                Vec3::new(dx0, bay_y0, bay_z0),
            ];
            let bay_back = [
                Vec3::new(x_in, bay_y1 - 0.006, bay_z0 + 0.010),
                Vec3::new(x_in, bay_y1 - 0.006, bay_z1 - 0.010),
                Vec3::new(x_in, bay_y0 + 0.006, bay_z1 - 0.010),
                Vec3::new(x_in, bay_y0 + 0.006, bay_z0 + 0.010),
            ];
            if any_unoccluded(&bay_mouth) {
                self.push_quad_filled(&mut faces_shoebox_recess, &bay_mouth, view_w, view_h);
                self.push_quad_parallel_shade(&mut hatch_lines, &bay_mouth, Some(0.022), true, cam_w, view_w, view_h);
            }
            self.push_loop_clipped_by_crt(&mut ctrl, &bay_mouth, cam_w, view_w, view_h);
            self.push_loop_clipped_by_crt(&mut cab, &bay_back, cam_w, view_w, view_h);
            for ci in 0..4 {
                self.push_seg_clipped_by_crt(&mut cab, bay_mouth[ci], bay_back[ci], cam_w, view_w, view_h);
            }

            let x_tip = dx0 - 0.032;
            for &pz in &aux_ports_z {
                let mut collar = Vec::with_capacity(8);
                let mut inner = Vec::with_capacity(8);
                let mut barrel_cap = Vec::with_capacity(8);
                for i in 0..8 {
                    let a = (i as f32 / 8.0) * 2.0 * PI;
                    let cy = a.sin();
                    let cz = a.cos();
                    collar.push(Vec3::new(x_in, y_port + cy * 0.022, pz + cz * 0.022));
                    inner.push(Vec3::new(x_in, y_port + cy * 0.010, pz + cz * 0.010));
                    barrel_cap.push(Vec3::new(x_tip, y_port + cy * 0.013, pz + cz * 0.013));
                }
                self.push_loop_clipped_by_crt(&mut ctrl, &collar, cam_w, view_w, view_h);
                self.push_loop_clipped_by_crt(&mut accent, &inner, cam_w, view_w, view_h);
                self.push_loop_clipped_by_crt(&mut ctrl, &barrel_cap, cam_w, view_w, view_h);
                for ri in [0usize, 2, 4, 6] {
                    self.push_seg_clipped_by_crt(
                        &mut ctrl,
                        Vec3::new(x_in, barrel_cap[ri].y, barrel_cap[ri].z),
                        barrel_cap[ri],
                        cam_w,
                        view_w,
                        view_h,
                    );
                }
            }
        }

        // Three curved aux cables routing from recessed jacks around the rear-left corner, strictly scene-occluded
        let bezier2 = |p0: Vec3, p1: Vec3, p2: Vec3, t: f32| -> Vec3 {
            let it = 1.0 - t;
            Vec3::new(
                it * it * p0.x + 2.0 * it * t * p1.x + t * t * p2.x,
                it * it * p0.y + 2.0 * it * t * p1.y + t * t * p2.y,
                it * it * p0.z + 2.0 * it * t * p1.z + t * t * p2.z,
            )
        };
        for (idx, &pz) in aux_ports_z.iter().enumerate() {
            let x_out = dx0 - 0.095 - idx as f32 * 0.026;
            let z_rear = dzb - 0.06 - idx as f32 * 0.025;
            let y_desk = y_floor + 0.022;

            let s1_p0 = Vec3::new(dx0 - 0.032, y_port, pz);
            let s1_p1 = Vec3::new(x_out, -0.75, pz - 0.08);
            let s1_p2 = Vec3::new(x_out, y_desk, dzb + 0.10);

            let s2_p0 = s1_p2;
            let s2_p1 = Vec3::new(x_out, y_desk, z_rear);
            let s2_p2 = Vec3::new(dx0 + 0.38, y_desk, z_rear);

            for (p0, p1, p2) in [(s1_p0, s1_p1, s1_p2), (s2_p0, s2_p1, s2_p2)] {
                for step_i in 0..6 {
                    let t0 = step_i as f32 / 6.0;
                    let t1 = (step_i + 1) as f32 / 6.0;
                    self.push_seg_clipped_by_scene(
                        &mut ctrl,
                        bezier2(p0, p1, p2, t0),
                        bezier2(p0, p1, p2, t1),
                        cam_w,
                        view_w,
                        view_h,
                    );
                }
            }
        }

        let visible_rect_for = |quad: &[Vec3; 4], face_vis: bool, pad: f32| -> (bool, (f32, f32, f32, f32)) {
            if !face_vis {
                return (false, (0.0, 0.0, 0.0, 0.0));
            }
            let c = Vec3::new(
                0.25 * (quad[0].x + quad[1].x + quad[2].x + quad[3].x),
                0.25 * (quad[0].y + quad[1].y + quad[2].y + quad[3].y),
                0.25 * (quad[0].z + quad[1].z + quad[2].z + quad[3].z),
            );
            let mut samples = Vec::with_capacity(9);
            for p in quad.iter().copied().chain([
                Vec3::new(0.5 * (quad[0].x + quad[1].x), 0.5 * (quad[0].y + quad[1].y), 0.5 * (quad[0].z + quad[1].z)),
                Vec3::new(0.5 * (quad[1].x + quad[2].x), 0.5 * (quad[1].y + quad[2].y), 0.5 * (quad[1].z + quad[2].z)),
                Vec3::new(0.5 * (quad[2].x + quad[3].x), 0.5 * (quad[2].y + quad[3].y), 0.5 * (quad[2].z + quad[3].z)),
                Vec3::new(0.5 * (quad[3].x + quad[0].x), 0.5 * (quad[3].y + quad[0].y), 0.5 * (quad[3].z + quad[0].z)),
                c,
            ]) {
                if !Self::point_occluded_by_crt(cam_w, p) {
                    samples.push(p);
                }
            }
            if samples.len() >= 2 {
                (true, self.project_bbox(&samples, view_w, view_h, pad))
            } else {
                (false, (0.0, 0.0, 0.0, 0.0))
            }
        };
        let (deck_top_hit_vis, slot_rect) = visible_rect_for(&well_pts, deck_top_vis, 0.015);
        let (deck_front_hit_vis, cd_slot_rect) = visible_rect_for(&cd_bezel, deck_front_vis, 0.018);
        let (_, deck_btn1_rect) = visible_rect_for(
            &[
                Vec3::new(dx0 + 0.085, dy_top + 0.001, 0.28),
                Vec3::new(dx0 + 0.190, dy_top + 0.001, 0.28),
                Vec3::new(dx0 + 0.190, dy_top + 0.001, 0.45),
                Vec3::new(dx0 + 0.085, dy_top + 0.001, 0.45),
            ],
            deck_top_vis,
            0.008,
        );
        let (_, deck_btn2_rect) = visible_rect_for(
            &[
                Vec3::new(dx0 + 0.220, dy_top + 0.001, 0.28),
                Vec3::new(dx0 + 0.325, dy_top + 0.001, 0.28),
                Vec3::new(dx0 + 0.325, dy_top + 0.001, 0.45),
                Vec3::new(dx0 + 0.220, dy_top + 0.001, 0.45),
            ],
            deck_top_vis,
            0.008,
        );
        let (_, deck_btn3_rect) = visible_rect_for(
            &[
                Vec3::new(dx0 + 0.355, dy_top + 0.001, 0.28),
                Vec3::new(dx0 + 0.460, dy_top + 0.001, 0.28),
                Vec3::new(dx0 + 0.460, dy_top + 0.001, 0.45),
                Vec3::new(dx0 + 0.355, dy_top + 0.001, 0.45),
            ],
            deck_top_vis,
            0.008,
        );

        let screen_fade = if bsod_active {
            if self.bsod_t < 0.05 {
                (self.bsod_t / 0.05).clamp(0.25, 1.0)
            } else if self.bsod_t > 0.96 {
                (1.0 - (self.bsod_t - 0.96) / 0.04).clamp(0.2, 1.0)
            } else {
                1.0
            }
        } else if self.soft_reset_t < 1.0 {
            if self.soft_reset_t < 0.45 {
                0.18
            } else {
                (0.18 + ((self.soft_reset_t - 0.45) / 0.35) * 0.82).min(1.0)
            }
        } else if self.slap_t >= 1.0 || self.slap_t < 0.28 {
            1.0
        } else if self.slap_t < 0.38 {
            1.0 - ((self.slap_t - 0.28) / 0.10) * 0.92
        } else if self.slap_t < 0.74 {
            0.08 - ((self.slap_t - 0.38) / 0.36) * 0.04
        } else if self.slap_t < 0.96 {
            (0.04 + ((self.slap_t - 0.74) / 0.22) * 0.96).min(1.0)
        } else {
            1.0
        };

        // Uncolored, realistically scaled anatomical 3D hand slamming from upper-left with dorsal thumb facing user (+Z) at ~25°
        if self.slap_t < 0.96 {
            self.emit_realistic_hand(
                &mut hand_fill,
                &mut hand_wire,
                &mut hand_detail,
                cam_w,
                cy_top,
                zf,
                view_w,
                view_h,
            );
        }

        let mut front_btn_quads: Vec<(usize, [(f32, f32); 4])> = Vec::with_capacity(11);
        if crt_front_vis {
            front_btn_quads.push((0, self.project_quad_2d(&pwr_btn_pts, view_w, view_h)));
            front_btn_quads.push((1, self.project_quad_2d(&vbi_btn_pts, view_w, view_h)));
            front_btn_quads.push((2, self.project_quad_2d(&rst_btn_pts, view_w, view_h)));
            front_btn_quads.push((3, self.project_quad_2d(&slap_pts, view_w, view_h)));
            front_btn_quads.push((4, self.project_quad_2d(&hidden_btn_pts, view_w, view_h)));
        }

        // Foreground 3D wireframe retro joystick (slides in on flash during boot, rests during Snake, launches off desk on slap)
        if (self.snake.active || (self.snake_boot_active && self.snake_boot_flash_triggered) || self.joy_fall_active) && self.view_mode != 2 {
            self.emit_retro_joystick(
                &mut joy_fill,
                &mut joy_wire,
                &mut joy_accent,
                &mut front_btn_quads,
                y_floor,
                zf,
                cam_w,
                view_w,
                view_h,
            );
        }

        CrtProjectedLayers {
            grid_inner,
            grid_outer,
            axis_x,
            axis_y,
            axis_z,
            back_edges: back,
            faces_lit,
            faces_mid,
            faces_dim,
            faces_deck,
            faces_shoebox,
            faces_shoebox_recess,
            cabinet_edges: cab,
            specular_edges: spec,
            screen_backing,
            screen_grid,
            screen_frame: scr,
            controls_edges: ctrl,
            knob_caps,
            knob_notches,
            engravings,
            accent_edges: accent,
            phosphor_trace: phos,
            flip_discs,
            screen_text,
            screen_fx,
            screen_err,
            btn_ripples,
            led_pwr,
            led_sig,
            led_dcd,
            led_pwr_glow,
            led_sig_glow,
            led_dcd_glow,
            crack_edges,
            bandaid_fill,
            bandaid_edges,
            hand_fill,
            hand_detail,
            hand_wire,
            hatch_lines,
            shelf_grey_fill: String::new(),
            shelf_grey_accent: String::new(),
            shelf_yellow_fill: String::new(),
            shelf_yellow_accent: String::new(),
            shelf_blue_fill: String::new(),
            shelf_blue_accent: String::new(),
            shelf_red_fill: String::new(),
            shelf_red_accent: String::new(),
            shelf_shade_light: String::new(),
            shelf_shade_dark: String::new(),
            shelf_user_text: String::new(),
            shelf_cal_fill: String::new(),
            shelf_cal_accent: String::new(),
            shelf_cal_text: String::new(),
            shelf_sel_fill: String::new(),
            shelf_sel_accent: String::new(),
            shelf_sel_text: String::new(),
            shelf_sel_tier: 0,
            shelf_sel_shade: 0,
            shelf_visible: false,
            phantom_tape_wire,
            phantom_tape_detail,
            joy_fill,
            joy_wire,
            joy_accent,
            stage_opacity: self.stage_opacity(),
            snake_active: self.snake.active || self.snake_boot_active,
            snake_rebinding: self.snake.active && self.snake.rebinding_slot.is_some(),
            screen_center: (scr_cx / view_w, scr_cy / view_h),
            screen_size: (scr_w / view_w, scr_h / view_h),
            screen_cos: scr_cos,
            yaw_deg: yaw_abs_deg,
            video_overlay_vis,
            knob1_rect,
            knob2_rect,
            knob3_rect,
            knob4_rect,
            slot_rect,
            cd_slot_rect,
            pwr_rect,
            svc_rect,
            vbi_rect,
            deck_btn1_rect,
            deck_btn2_rect,
            deck_btn3_rect,
            disp_rect,
            slap_rect,
            front_btn_quads,
            shelf_quads: Vec::new(),
            pwr_pulse: self.power_pulse,
            sync_tear: self.sync_tear,
            screen_fade,
            bsod_active,
            power_on: self.power_on,
            side_view: self.view_mode == 1,
            view_mode: self.view_mode,
            right_vis: crt_front_vis,
            front_vis: crt_front_vis,
            right_panel_vis: crt_right_vis,
            deck_top_vis: deck_top_hit_vis,
            deck_front_vis: deck_front_hit_vis,
        }
    }

    fn push_knob_right(
        &self,
        buf: &mut String,
        cap_buf: &mut String,
        notch_buf: &mut String,
        plate_buf: &mut String,
        engrave_buf: &mut String,
        hatch_buf: &mut String,
        center: Vec3,
        r: f32,
        depth: f32,
        norm: f32,
        view_w: f32,
        view_h: f32,
    ) {
        let sides = 16;
        let mut cap_pts = Vec::with_capacity(sides);
        let mut rim_pts = Vec::with_capacity(sides);
        let mut floor_pts = Vec::with_capacity(sides);
        let mut plate_pts = Vec::with_capacity(sides);
        for i in 0..sides {
            let a = (i as f32 / sides as f32) * 2.0 * PI;
            let dy = a.sin();
            let dz = a.cos();
            cap_pts.push(Vec3::new(center.x + depth - 0.012, center.y + dy * r * 0.88, center.z + dz * r * 0.88));
            rim_pts.push(Vec3::new(center.x, center.y + dy * r * 1.32, center.z + dz * r * 1.32));
            floor_pts.push(Vec3::new(center.x - 0.018, center.y + dy * r * 1.12, center.z + dz * r * 1.12));
            plate_pts.push(Vec3::new(center.x, center.y + dy * r * 1.28, center.z + dz * r * 1.28));
        }

        for (i, p) in plate_pts.iter().enumerate() {
            let (sx, sy, _) = self.project(*p, view_w, view_h);
            if i == 0 {
                let _ = write!(plate_buf, "M {:.1} {:.1} ", sx, sy);
            } else {
                let _ = write!(plate_buf, "L {:.1} {:.1} ", sx, sy);
            }
        }
        plate_buf.push_str("Z ");
        self.push_loop(buf, &rim_pts, view_w, view_h);
        self.push_loop(engrave_buf, &floor_pts, view_w, view_h);
        for ri in [0usize, 4, 8, 12] {
            self.push_seg(engrave_buf, rim_pts[ri], floor_pts[ri], view_w, view_h);
        }

        // Fine single-direction parallel chords in the shadowed crescent of the dial pocket
        let cfg = self.light_preset.config();
        let r_c = r * 1.10;
        let ang_h = if cfg.angle_sign >= 0.0 { PI * 0.25 } else { -PI * 0.25 };
        let dir_z = ang_h.cos();
        let dir_y = ang_h.sin();
        let perp_z = -dir_y;
        let perp_y = dir_z;
        for k in -4..=4 {
            let d = (k as f32) * (r * 0.24);
            let h2 = r_c * r_c - d * d;
            if h2 <= 1e-5 {
                continue;
            }
            let half = h2.sqrt();
            if half < 0.008 {
                continue;
            }
            let cz = perp_z * d;
            let cy = perp_y * d;
            // Only shade the pocket crescent facing away from the active light direction
            if cz * cfg.light_dir.z + cy * cfg.light_dir.y <= r_c * 0.22 {
                self.push_seg(
                    hatch_buf,
                    Vec3::new(center.x - 0.016, center.y + cy - dir_y * half, center.z + cz - dir_z * half),
                    Vec3::new(center.x - 0.016, center.y + cy + dir_y * half, center.z + cz + dir_z * half),
                    view_w,
                    view_h,
                );
            }
        }

        for (i, p) in cap_pts.iter().enumerate() {
            let (sx, sy, _) = self.project(*p, view_w, view_h);
            if i == 0 {
                let _ = write!(cap_buf, "M {:.1} {:.1} ", sx, sy);
            } else {
                let _ = write!(cap_buf, "L {:.1} {:.1} ", sx, sy);
            }
        }
        cap_buf.push_str("Z ");

        for i in 0..20 {
            let a = (i as f32 / 20.0) * 2.0 * PI;
            let p_back = Vec3::new(center.x - 0.010, center.y + a.sin() * r, center.z + a.cos() * r);
            let p_front = Vec3::new(center.x + depth - 0.012, center.y + a.sin() * r * 0.94, center.z + a.cos() * r * 0.94);
            self.push_seg(buf, p_back, p_front, view_w, view_h);
        }
        self.push_loop(buf, &cap_pts, view_w, view_h);

        for i in 0..=10 {
            let a = (225.0 - (i as f32 / 10.0) * 270.0).to_radians();
            let p0 = Vec3::new(center.x, center.y + a.sin() * r * 1.38, center.z + a.cos() * r * 1.38);
            let p1 = Vec3::new(center.x, center.y + a.sin() * r * 1.54, center.z + a.cos() * r * 1.54);
            self.push_seg(engrave_buf, p0, p1, view_w, view_h);
        }

        let ang = (225.0 - norm.clamp(0.0, 1.0) * 270.0).to_radians();
        let tick_outer = Vec3::new(
            center.x + depth - 0.012,
            center.y + ang.sin() * (r * 0.84),
            center.z + ang.cos() * (r * 0.84),
        );
        let tick_inner = Vec3::new(
            center.x + depth - 0.012,
            center.y + ang.sin() * (r * 0.22),
            center.z + ang.cos() * (r * 0.22),
        );
        self.push_seg(notch_buf, tick_inner, tick_outer, view_w, view_h);
    }

    fn push_bezel_phosphor(&self, buf: &mut String, loop_pts: &[Vec3], phase: f32, span: f32, view_w: f32, view_h: f32) {
        let n = loop_pts.len();
        let sample_at = |t: f32| -> Vec3 {
            let u = t.rem_euclid(1.0) * n as f32;
            let idx = (u.floor() as usize) % n;
            let next = (idx + 1) % n;
            let f = u.fract();
            Vec3::new(
                loop_pts[idx].x + (loop_pts[next].x - loop_pts[idx].x) * f,
                loop_pts[idx].y + (loop_pts[next].y - loop_pts[idx].y) * f,
                loop_pts[idx].z + (loop_pts[next].z - loop_pts[idx].z) * f,
            )
        };

        let steps = 10;
        for i in 0..steps {
            let t0 = phase - span * (i as f32 / steps as f32);
            let t1 = phase - span * ((i + 1) as f32 / steps as f32);
            self.push_seg(buf, sample_at(t0), sample_at(t1), view_w, view_h);
        }
    }

    fn glyph_5x5(ch: char) -> [u8; 5] {
        match ch {
            'S' => [0b01111, 0b10000, 0b01110, 0b00001, 0b11110],
            'T' => [0b11111, 0b00100, 0b00100, 0b00100, 0b00100],
            'B' => [0b11110, 0b10001, 0b11110, 0b10001, 0b11110],
            'Y' => [0b10001, 0b01010, 0b00100, 0b00100, 0b00100],
            'L' => [0b10000, 0b10000, 0b10000, 0b10000, 0b11111],
            'O' => [0b01110, 0b10001, 0b10001, 0b10001, 0b01110],
            'C' => [0b01111, 0b10000, 0b10000, 0b10000, 0b01111],
            'K' => [0b10001, 0b10010, 0b11100, 0b10010, 0b10001],
            'D' => [0b11110, 0b10001, 0b10001, 0b10001, 0b11110],
            'H' => [0b10001, 0b10001, 0b11111, 0b10001, 0b10001],
            'F' => [0b11111, 0b10000, 0b11110, 0b10000, 0b10000],
            'M' => [0b10001, 0b11011, 0b10101, 0b10001, 0b10001],
            'A' => [0b01110, 0b10001, 0b11111, 0b10001, 0b10001],
            'E' => [0b11111, 0b10000, 0b11110, 0b10000, 0b11111],
            'I' => [0b11111, 0b00100, 0b00100, 0b00100, 0b11111],
            'N' => [0b10001, 0b11001, 0b10101, 0b10011, 0b10001],
            'P' => [0b11110, 0b10001, 0b11110, 0b10000, 0b10000],
            'R' => [0b11110, 0b10001, 0b11110, 0b10010, 0b10001],
            'V' => [0b10001, 0b10001, 0b10001, 0b01010, 0b00100],
            'U' => [0b10001, 0b10001, 0b10001, 0b10001, 0b01110],
            'X' => [0b10001, 0b01010, 0b00100, 0b01010, 0b10001],
            '+' => [0b00000, 0b00100, 0b01110, 0b00100, 0b00000],
            '-' => [0b00000, 0b00000, 0b01110, 0b00000, 0b00000],
            '.' => [0b00000, 0b00000, 0b00000, 0b00000, 0b00100],
            '%' => [0b11001, 0b11010, 0b00100, 0b01011, 0b10011],
            '0' => [0b01110, 0b10011, 0b10101, 0b11001, 0b01110],
            '1' => [0b00100, 0b01100, 0b00100, 0b00100, 0b01110],
            '2' => [0b01110, 0b10001, 0b00110, 0b01000, 0b11111],
            '3' => [0b11110, 0b00001, 0b01110, 0b00001, 0b11110],
            '4' => [0b10010, 0b10010, 0b11111, 0b00010, 0b00010],
            '5' => [0b11111, 0b10000, 0b11110, 0b00001, 0b11110],
            '6' => [0b01111, 0b10000, 0b11110, 0b10001, 0b01110],
            '7' => [0b11111, 0b00010, 0b00100, 0b01000, 0b01000],
            '8' => [0b01110, 0b10001, 0b01110, 0b10001, 0b01110],
            '9' => [0b01110, 0b10001, 0b01111, 0b00001, 0b11110],
            _ => [0, 0, 0, 0, 0],
        }
    }

    fn push_flip_disc_text(
        &self,
        buf: &mut String,
        text: &str,
        x0: f32,
        x1: f32,
        y_top: f32,
        y_bot: f32,
        zf: f32,
        view_w: f32,
        view_h: f32,
    ) {
        let chars: Vec<char> = text.chars().take(9).collect();
        if chars.is_empty() {
            return;
        }
        let total_cols = (chars.len() * 6).saturating_sub(1).max(1) as f32;
        let cw = (x1 - x0) / total_cols;
        let ch_h = (y_top - y_bot) / 5.0;
        let pad_x = cw * 0.16;
        let pad_y = ch_h * 0.16;

        for (ci, &ch) in chars.iter().enumerate() {
            let rows = Self::glyph_5x5(ch);
            let base_col = (ci * 6) as f32;
            for (r, &mask) in rows.iter().enumerate() {
                for c in 0..5 {
                    if (mask >> (4 - c)) & 1 == 1 {
                        let px0 = x0 + (base_col + c as f32) * cw + pad_x;
                        let px1 = x0 + (base_col + c as f32 + 1.0) * cw - pad_x;
                        let py0 = y_top - (r as f32) * ch_h - pad_y;
                        let py1 = y_top - (r as f32 + 1.0) * ch_h + pad_y;
                        let p0 = self.project(Vec3::new(px0, py0, zf), view_w, view_h);
                        let p1 = self.project(Vec3::new(px1, py0, zf), view_w, view_h);
                        let p2 = self.project(Vec3::new(px1, py1, zf), view_w, view_h);
                        let p3 = self.project(Vec3::new(px0, py1, zf), view_w, view_h);
                        let _ = write!(
                            buf,
                            "M {:.1} {:.1} L {:.1} {:.1} L {:.1} {:.1} L {:.1} {:.1} Z ",
                            p0.0, p0.1, p1.0, p1.1, p2.0, p2.1, p3.0, p3.1
                        );
                    }
                }
            }
        }
    }

    fn push_flip_disc_plane(
        &self,
        buf: &mut String,
        text: &str,
        origin: Vec3,
        u_axis: Vec3,
        v_axis: Vec3,
        total_w: f32,
        total_h: f32,
        view_w: f32,
        view_h: f32,
    ) {
        let chars: Vec<char> = text.chars().take(6).collect();
        if chars.is_empty() {
            return;
        }
        let total_cols = (chars.len() * 6).saturating_sub(1).max(1) as f32;
        let cw = total_w / total_cols;
        let ch_h = total_h / 5.0;
        let pad_u = cw * 0.16;
        let pad_v = ch_h * 0.16;

        let pt_at = |du: f32, dv: f32| -> Vec3 {
            Vec3::new(
                origin.x + du * u_axis.x + dv * v_axis.x,
                origin.y + du * u_axis.y + dv * v_axis.y,
                origin.z + du * u_axis.z + dv * v_axis.z,
            )
        };

        for (ci, &ch) in chars.iter().enumerate() {
            let rows = Self::glyph_5x5(ch.to_ascii_uppercase());
            let base_col = (ci * 6) as f32;
            for (r, &mask) in rows.iter().enumerate() {
                for c in 0..5 {
                    if (mask >> (4 - c)) & 1 == 1 {
                        let u0 = (base_col + c as f32) * cw + pad_u;
                        let u1 = (base_col + c as f32 + 1.0) * cw - pad_u;
                        let v0 = (r as f32) * ch_h + pad_v;
                        let v1 = (r as f32 + 1.0) * ch_h - pad_v;
                        self.push_quad_filled(
                            buf,
                            &[pt_at(u0, v0), pt_at(u1, v0), pt_at(u1, v1), pt_at(u0, v1)],
                            view_w,
                            view_h,
                        );
                    }
                }
            }
        }
    }

    fn push_quad_filled(&self, buf: &mut String, pts: &[Vec3; 4], view_w: f32, view_h: f32) {
        let p0 = self.project(pts[0], view_w, view_h);
        let p1 = self.project(pts[1], view_w, view_h);
        let p2 = self.project(pts[2], view_w, view_h);
        let p3 = self.project(pts[3], view_w, view_h);
        let _ = write!(
            buf,
            "M {:.1} {:.1} L {:.1} {:.1} L {:.1} {:.1} L {:.1} {:.1} Z ",
            p0.0, p0.1, p1.0, p1.1, p2.0, p2.1, p3.0, p3.1
        );
    }

    fn vector_glyph(ch: char) -> &'static [(f32, f32, f32, f32)] {
        match ch.to_ascii_uppercase() {
            'A' => &[(0.0, 0.0, 0.5, 1.0), (0.5, 1.0, 1.0, 0.0), (0.2, 0.4, 0.8, 0.4)],
            'B' => &[(0.0, 0.0, 0.0, 1.0), (0.0, 1.0, 0.75, 1.0), (0.75, 1.0, 0.9, 0.85), (0.9, 0.65, 0.75, 0.5), (0.0, 0.5, 0.75, 0.5), (0.75, 0.5, 0.95, 0.35), (0.95, 0.35, 0.95, 0.15), (0.95, 0.15, 0.75, 0.0), (0.75, 0.0, 0.0, 0.0), (0.9, 0.85, 0.9, 0.65)],
            'C' => &[(1.0, 0.85, 0.75, 1.0), (0.75, 1.0, 0.25, 1.0), (0.25, 1.0, 0.0, 0.75), (0.0, 0.75, 0.0, 0.25), (0.0, 0.25, 0.25, 0.0), (0.25, 0.0, 0.75, 0.0), (0.75, 0.0, 1.0, 0.15)],
            'D' => &[(0.0, 0.0, 0.0, 1.0), (0.0, 1.0, 0.65, 1.0), (0.65, 1.0, 1.0, 0.75), (1.0, 0.75, 1.0, 0.25), (1.0, 0.25, 0.65, 0.0), (0.65, 0.0, 0.0, 0.0)],
            'E' => &[(1.0, 1.0, 0.0, 1.0), (0.0, 1.0, 0.0, 0.0), (0.0, 0.0, 1.0, 0.0), (0.0, 0.52, 0.75, 0.52)],
            'F' => &[(1.0, 1.0, 0.0, 1.0), (0.0, 1.0, 0.0, 0.0), (0.0, 0.52, 0.75, 0.52)],
            'G' => &[(0.95, 0.85, 0.75, 1.0), (0.75, 1.0, 0.25, 1.0), (0.25, 1.0, 0.0, 0.75), (0.0, 0.75, 0.0, 0.25), (0.0, 0.25, 0.25, 0.0), (0.25, 0.0, 0.85, 0.0), (0.85, 0.0, 1.0, 0.2), (1.0, 0.2, 1.0, 0.45), (1.0, 0.45, 0.55, 0.45)],
            'H' => &[(0.0, 0.0, 0.0, 1.0), (1.0, 0.0, 1.0, 1.0), (0.0, 0.5, 1.0, 0.5)],
            'I' => &[(0.15, 1.0, 0.85, 1.0), (0.5, 1.0, 0.5, 0.0), (0.15, 0.0, 0.85, 0.0)],
            'J' => &[(0.2, 1.0, 0.9, 1.0), (0.75, 1.0, 0.75, 0.2), (0.75, 0.2, 0.5, 0.0), (0.5, 0.0, 0.2, 0.0), (0.2, 0.0, 0.0, 0.25)],
            'K' => &[(0.0, 0.0, 0.0, 1.0), (0.95, 1.0, 0.0, 0.45), (0.25, 0.6, 1.0, 0.0)],
            'L' => &[(0.0, 1.0, 0.0, 0.0), (0.0, 0.0, 0.95, 0.0)],
            'M' => &[(0.0, 0.0, 0.0, 1.0), (0.0, 1.0, 0.5, 0.45), (0.5, 0.45, 1.0, 1.0), (1.0, 1.0, 1.0, 0.0)],
            'N' => &[(0.0, 0.0, 0.0, 1.0), (0.0, 1.0, 1.0, 0.0), (1.0, 0.0, 1.0, 1.0)],
            'O' => &[(0.25, 1.0, 0.75, 1.0), (0.75, 1.0, 1.0, 0.75), (1.0, 0.75, 1.0, 0.25), (1.0, 0.25, 0.75, 0.0), (0.75, 0.0, 0.25, 0.0), (0.25, 0.0, 0.0, 0.25), (0.0, 0.25, 0.0, 0.75), (0.0, 0.75, 0.25, 1.0)],
            'P' => &[(0.0, 0.0, 0.0, 1.0), (0.0, 1.0, 0.75, 1.0), (0.75, 1.0, 1.0, 0.8), (1.0, 0.8, 1.0, 0.65), (1.0, 0.65, 0.75, 0.5), (0.75, 0.5, 0.0, 0.5)],
            'Q' => &[(0.25, 1.0, 0.75, 1.0), (0.75, 1.0, 1.0, 0.75), (1.0, 0.75, 1.0, 0.25), (1.0, 0.25, 0.75, 0.0), (0.75, 0.0, 0.25, 0.0), (0.25, 0.0, 0.0, 0.25), (0.0, 0.25, 0.0, 0.75), (0.0, 0.75, 0.25, 1.0), (0.55, 0.3, 1.0, -0.05)],
            'R' => &[(0.0, 0.0, 0.0, 1.0), (0.0, 1.0, 0.75, 1.0), (0.75, 1.0, 1.0, 0.8), (1.0, 0.8, 1.0, 0.65), (1.0, 0.65, 0.75, 0.5), (0.75, 0.5, 0.0, 0.5), (0.45, 0.5, 1.0, 0.0)],
            'S' => &[(0.95, 0.88, 0.75, 1.0), (0.75, 1.0, 0.2, 1.0), (0.2, 1.0, 0.0, 0.8), (0.0, 0.8, 0.0, 0.65), (0.0, 0.65, 0.25, 0.52), (0.25, 0.52, 0.75, 0.48), (0.75, 0.48, 1.0, 0.35), (1.0, 0.35, 1.0, 0.18), (1.0, 0.18, 0.78, 0.0), (0.78, 0.0, 0.2, 0.0), (0.2, 0.0, 0.0, 0.14)],
            'T' => &[(0.0, 1.0, 1.0, 1.0), (0.5, 1.0, 0.5, 0.0)],
            'U' => &[(0.0, 1.0, 0.0, 0.22), (0.0, 0.22, 0.25, 0.0), (0.25, 0.0, 0.75, 0.0), (0.75, 0.0, 1.0, 0.22), (1.0, 0.22, 1.0, 1.0)],
            'V' => &[(0.0, 1.0, 0.5, 0.0), (0.5, 0.0, 1.0, 1.0)],
            'W' => &[(0.0, 1.0, 0.22, 0.0), (0.22, 0.0, 0.5, 0.55), (0.5, 0.55, 0.78, 0.0), (0.78, 0.0, 1.0, 1.0)],
            'X' => &[(0.0, 1.0, 1.0, 0.0), (0.0, 0.0, 1.0, 1.0)],
            'Y' => &[(0.0, 1.0, 0.5, 0.5), (1.0, 1.0, 0.5, 0.5), (0.5, 0.5, 0.5, 0.0)],
            'Z' => &[(0.0, 1.0, 1.0, 1.0), (1.0, 1.0, 0.0, 0.0), (0.0, 0.0, 1.0, 0.0)],
            '0' => &[(0.2, 1.0, 0.8, 1.0), (0.8, 1.0, 1.0, 0.8), (1.0, 0.8, 1.0, 0.2), (1.0, 0.2, 0.8, 0.0), (0.8, 0.0, 0.2, 0.0), (0.2, 0.0, 0.0, 0.2), (0.0, 0.2, 0.0, 0.8), (0.0, 0.8, 0.2, 1.0), (0.15, 0.15, 0.85, 0.85)],
            '1' => &[(0.25, 0.78, 0.55, 1.0), (0.55, 1.0, 0.55, 0.0), (0.2, 0.0, 0.9, 0.0)],
            '2' => &[(0.05, 0.8, 0.25, 1.0), (0.25, 1.0, 0.8, 1.0), (0.8, 1.0, 1.0, 0.8), (1.0, 0.8, 0.95, 0.55), (0.95, 0.55, 0.0, 0.0), (0.0, 0.0, 1.0, 0.0)],
            '3' => &[(0.05, 0.85, 0.25, 1.0), (0.25, 1.0, 0.8, 1.0), (0.8, 1.0, 1.0, 0.8), (1.0, 0.8, 0.75, 0.52), (0.35, 0.52, 0.75, 0.52), (0.75, 0.52, 1.0, 0.28), (1.0, 0.28, 0.8, 0.0), (0.8, 0.0, 0.2, 0.0), (0.2, 0.0, 0.0, 0.15)],
            '4' => &[(0.78, 0.0, 0.78, 1.0), (0.78, 1.0, 0.0, 0.32), (0.0, 0.32, 1.0, 0.32)],
            '5' => &[(0.95, 1.0, 0.05, 1.0), (0.05, 1.0, 0.05, 0.55), (0.05, 0.55, 0.78, 0.55), (0.78, 0.55, 1.0, 0.35), (1.0, 0.35, 1.0, 0.18), (1.0, 0.18, 0.78, 0.0), (0.78, 0.0, 0.18, 0.0), (0.18, 0.0, 0.0, 0.14)],
            '6' => &[(0.85, 0.9, 0.65, 1.0), (0.65, 1.0, 0.25, 1.0), (0.25, 1.0, 0.0, 0.7), (0.0, 0.7, 0.0, 0.2), (0.0, 0.2, 0.25, 0.0), (0.25, 0.0, 0.78, 0.0), (0.78, 0.0, 1.0, 0.22), (1.0, 0.22, 0.78, 0.48), (0.78, 0.48, 0.0, 0.48)],
            '7' => &[(0.0, 1.0, 1.0, 1.0), (1.0, 1.0, 0.35, 0.0)],
            '8' => &[(0.2, 0.5, 0.8, 0.5), (0.2, 0.5, 0.05, 0.68), (0.05, 0.68, 0.05, 0.85), (0.05, 0.85, 0.25, 1.0), (0.25, 1.0, 0.75, 1.0), (0.75, 1.0, 0.95, 0.85), (0.95, 0.85, 0.95, 0.68), (0.95, 0.68, 0.8, 0.5), (0.2, 0.5, 0.0, 0.32), (0.0, 0.32, 0.0, 0.15), (0.0, 0.15, 0.22, 0.0), (0.22, 0.0, 0.78, 0.0), (0.78, 0.0, 1.0, 0.15), (1.0, 0.15, 1.0, 0.32), (1.0, 0.32, 0.8, 0.5)],
            '9' => &[(0.15, 0.1, 0.35, 0.0), (0.35, 0.0, 0.75, 0.0), (0.75, 0.0, 1.0, 0.3), (1.0, 0.3, 1.0, 0.8), (1.0, 0.8, 0.75, 1.0), (0.75, 1.0, 0.22, 1.0), (0.22, 1.0, 0.0, 0.78), (0.0, 0.78, 0.22, 0.52), (0.22, 0.52, 1.0, 0.52)],
            '+' => &[(0.5, 0.18, 0.5, 0.82), (0.15, 0.5, 0.85, 0.5)],
            '-' => &[(0.15, 0.5, 0.85, 0.5)],
            '.' => &[(0.42, 0.0, 0.58, 0.0), (0.42, 0.0, 0.42, 0.14), (0.58, 0.0, 0.58, 0.14)],
            ',' => &[(0.55, 0.18, 0.42, -0.08)],
            ':' => &[(0.50, 0.78, 0.50, 0.62), (0.50, 0.34, 0.50, 0.18)],
            '(' => &[(0.82, 1.0, 0.42, 0.78), (0.42, 0.78, 0.32, 0.50), (0.32, 0.50, 0.42, 0.22), (0.42, 0.22, 0.82, 0.0)],
            ')' => &[(0.18, 1.0, 0.58, 0.78), (0.58, 0.78, 0.68, 0.50), (0.68, 0.50, 0.58, 0.22), (0.58, 0.22, 0.18, 0.0)],
            '%' => &[
                (0.15, 0.0, 0.85, 1.0),
                (0.15, 0.92, 0.32, 0.92),
                (0.32, 0.92, 0.32, 0.72),
                (0.32, 0.72, 0.15, 0.72),
                (0.15, 0.72, 0.15, 0.92),
                (0.68, 0.28, 0.85, 0.28),
                (0.85, 0.28, 0.85, 0.08),
                (0.85, 0.08, 0.68, 0.08),
                (0.68, 0.08, 0.68, 0.28),
            ],
            '|' => &[(0.50, 0.05, 0.50, 0.95)],
            '\\' => &[(0.10, 1.0, 0.90, 0.0)],
            '/' => &[(0.1, 0.0, 0.9, 1.0)],
            '>' => &[(0.15, 0.85, 0.85, 0.5), (0.85, 0.5, 0.15, 0.15)],
            '[' => &[(0.7, 1.0, 0.3, 1.0), (0.3, 1.0, 0.3, 0.0), (0.3, 0.0, 0.7, 0.0)],
            ']' => &[(0.3, 1.0, 0.7, 1.0), (0.7, 1.0, 0.7, 0.0), (0.7, 0.0, 0.3, 0.0)],
            _ => &[],
        }
    }

    fn push_dome_terminal_line(
        &self,
        buf: &mut String,
        text: &str,
        u_left: f32,
        v_center: f32,
        char_h: f32,
        max_right_u: f32,
        dome_pt: &impl Fn(f32, f32) -> Vec3,
        view_w: f32,
        view_h: f32,
    ) -> f32 {
        let chars: Vec<char> = text.chars().collect();
        if chars.is_empty() {
            return u_left;
        }
        let n = chars.len() as f32;
        let step_ratio = 1.30_f32;
        let avail_u = (max_right_u - u_left).max(0.1);
        let char_w = (char_h * 0.56).min(avail_u / (n * step_ratio).max(1.0));
        let adv = char_w * step_ratio;

        for (ci, &ch) in chars.iter().enumerate() {
            let uc = u_left + ci as f32 * adv;
            let segs = Self::vector_glyph(ch);
            for &(x0, y0, x1, y1) in segs {
                let u0 = (uc + x0 * char_w).clamp(-0.95, 0.95);
                let v0 = (v_center + (y0 - 0.5) * char_h).clamp(-0.92, 0.92);
                let u1 = (uc + x1 * char_w).clamp(-0.95, 0.95);
                let v1 = (v_center + (y1 - 0.5) * char_h).clamp(-0.92, 0.92);
                let mut p0 = dome_pt(u0, v0);
                let mut p1 = dome_pt(u1, v1);
                p0.z += 0.004;
                p1.z += 0.004;
                self.push_seg(buf, p0, p1, view_w, view_h);
            }
        }
        u_left + chars.len() as f32 * adv
    }

    fn push_plane_vector_text(
        &self,
        buf: &mut String,
        text: &str,
        origin: Vec3,
        u_axis: Vec3,
        v_axis: Vec3,
        char_w: f32,
        char_h: f32,
        clip_crt: bool,
        cam: Vec3,
        view_w: f32,
        view_h: f32,
    ) {
        let adv = char_w * 1.32;
        for (ci, ch) in text.chars().enumerate() {
            let u_off = ci as f32 * adv;
            for &(x0, y0, x1, y1) in Self::vector_glyph(ch) {
                let du0 = u_off + x0 * char_w;
                let dv0 = y0 * char_h;
                let du1 = u_off + x1 * char_w;
                let dv1 = y1 * char_h;
                let p0 = Vec3::new(
                    origin.x + du0 * u_axis.x + dv0 * v_axis.x,
                    origin.y + du0 * u_axis.y + dv0 * v_axis.y,
                    origin.z + du0 * u_axis.z + dv0 * v_axis.z,
                );
                let p1 = Vec3::new(
                    origin.x + du1 * u_axis.x + dv1 * v_axis.x,
                    origin.y + du1 * u_axis.y + dv1 * v_axis.y,
                    origin.z + du1 * u_axis.z + dv1 * v_axis.z,
                );
                if clip_crt {
                    self.push_seg_clipped_by_crt(buf, p0, p1, cam, view_w, view_h);
                } else {
                    self.push_seg(buf, p0, p1, view_w, view_h);
                }
            }
        }
    }

    fn emit_realistic_hand(
        &self,
        hand_fill: &mut String,
        hand_wire: &mut String,
        hand_detail: &mut String,
        cam_w: Vec3,
        cy_top: f32,
        zf: f32,
        view_w: f32,
        view_h: f32,
    ) {
        let t = self.slap_t;
        // 4-phase organic fluid slap choreography with strict CRT roof clearance (zero mesh penetration)
        let (x_off, y_off, hand_roll, finger_lag, thumb_dip) = if t < 0.16 {
            let u = t / 0.16;
            let ease = 1.0 - (1.0 - u) * (1.0 - u);
            (-0.32 * (1.0 - ease), 0.92 - 0.44 * ease, 0.22 * ease, 0.14 * ease, 0.62)
        } else if t < 0.28 {
            let u = (t - 0.16) / 0.12;
            let acc = u * u * u;
            (
                0.0,
                0.48 * (1.0 - acc),
                0.22 * (1.0 - acc),
                0.14 * (1.0 - u * u) + 0.09 * (u * PI).sin(),
                0.62 + 0.38 * acc,
            )
        } else if t < 0.44 {
            let u = (t - 0.28) / 0.16;
            let press = (u * PI).sin();
            (
                0.0,
                press * 0.014 * (1.0 - u),
                0.015 * (1.0 - press),
                0.0,
                1.0 + 0.04 * press,
            )
        } else {
            let u = ((t - 0.44) / 0.52).min(1.0);
            let ease = u * u * (3.0 - 2.0 * u);
            let roll = -0.24 * (u * PI).sin();
            let min_lift = if roll < 0.0 { 0.96 * (-roll).sin() } else { 0.0 };
            let lift = (0.96 * ease).max(min_lift);
            let clearance = (lift - min_lift).clamp(0.0, 0.25);
            let lag = -0.22 * (u * PI * 0.85).sin() * (clearance / 0.12).min(1.0);
            (-0.34 * ease, lift, roll, lag, 1.0 - 0.20 * ease)
        };

        let cr = hand_roll.cos();
        let sr = hand_roll.sin();
        let hand_pt = |lx: f32, ly: f32, lz: f32| -> Vec3 {
            let rx = -0.25 + (lx + 0.25) * cr - ly * sr;
            let ry = (lx + 0.25) * sr + ly * cr;
            Vec3::new(rx + x_off, cy_top + 0.014 + y_off + ry, lz)
        };

        let sub = |a: Vec3, b: Vec3| Vec3::new(a.x - b.x, a.y - b.y, a.z - b.z);
        let cross = |a: Vec3, b: Vec3| {
            Vec3::new(
                a.y * b.z - a.z * b.y,
                a.z * b.x - a.x * b.z,
                a.x * b.y - a.y * b.x,
            )
        };

        let mut quads: Vec<[Vec3; 4]> = Vec::with_capacity(260);
        // (a, b, f0, f1, force_wire, is_detail)
        let mut edges: Vec<(Vec3, Vec3, usize, Option<usize>, bool, bool)> = Vec::with_capacity(520);

        let build_rings = |stations: &[(Vec3, f32, f32)], v_hint: Vec3| -> Vec<[Vec3; 8]> {
            let n = stations.len();
            let mut rings = Vec::with_capacity(n);
            for k in 0..n {
                let c = stations[k].0;
                let ry = stations[k].1;
                let rz = stations[k].2;
                let tan = if k == 0 {
                    sub(stations[1].0, stations[0].0).normalized()
                } else if k + 1 == n {
                    sub(stations[k].0, stations[k - 1].0).normalized()
                } else {
                    sub(stations[k + 1].0, stations[k - 1].0).normalized()
                };
                let u_up = cross(v_hint, tan).normalized();
                let v_fr = cross(tan, u_up).normalized();
                let mut ring = [c; 8];
                for i in 0..8 {
                    let a = (i as f32 / 8.0) * 2.0 * PI;
                    let ca = a.cos();
                    let sa = a.sin();
                    ring[i] = Vec3::new(
                        c.x + v_fr.x * (rz * ca) + u_up.x * (ry * sa),
                        c.y + v_fr.y * (rz * ca) + u_up.y * (ry * sa),
                        c.z + v_fr.z * (rz * ca) + u_up.z * (ry * sa),
                    );
                }
                rings.push(ring);
            }
            rings
        };

        let mut add_tube = |rings: &[[Vec3; 8]],
                            cap_start: bool,
                            cap_end: bool,
                            ridge_mask: u8,
                            detail_rings: &[usize]| {
            if rings.len() < 2 {
                return;
            }
            let seg_count = rings.len() - 1;
            let base_q = quads.len();

            for s in 0..seg_count {
                let r0 = &rings[s];
                let r1 = &rings[s + 1];
                for i in 0..8 {
                    let next = (i + 1) % 8;
                    quads.push([r0[i], r1[i], r1[next], r0[next]]);
                }
            }

            let mut start_cap_q = [None; 8];
            if cap_start {
                let r = &rings[0];
                let q0 = quads.len();
                quads.push([r[0], r[1], r[2], r[3]]);
                let q1 = quads.len();
                quads.push([r[3], r[4], r[5], r[6]]);
                let q2 = quads.len();
                quads.push([r[6], r[7], r[0], r[3]]);
                start_cap_q = [Some(q0), Some(q0), Some(q0), Some(q1), Some(q1), Some(q1), Some(q2), Some(q2)];
            }

            let mut end_cap_q = [None; 8];
            if cap_end {
                let r = &rings[seg_count];
                let q0 = quads.len();
                quads.push([r[3], r[2], r[1], r[0]]);
                let q1 = quads.len();
                quads.push([r[6], r[5], r[4], r[3]]);
                let q2 = quads.len();
                quads.push([r[3], r[0], r[7], r[6]]);
                end_cap_q = [Some(q0), Some(q0), Some(q0), Some(q1), Some(q1), Some(q1), Some(q2), Some(q2)];
            }

            for s in 0..seg_count {
                let r0 = &rings[s];
                let r1 = &rings[s + 1];
                let is_det = detail_rings.contains(&s);
                for i in 0..8 {
                    let next = (i + 1) % 8;
                    let q_idx = base_q + s * 8 + i;
                    let q_prev_i = base_q + s * 8 + ((i + 7) % 8);
                    let force_ridge = (ridge_mask & (1 << i)) != 0;
                    // Longitudinal edge along r0[i] -> r1[i]
                    edges.push((r0[i], r1[i], q_idx, Some(q_prev_i), force_ridge, false));
                    // Circumferential start ring edge r0[i] -> r0[next]
                    let prev_ring_f = if s > 0 {
                        Some(base_q + (s - 1) * 8 + i)
                    } else {
                        start_cap_q[i]
                    };
                    edges.push((r0[i], r0[next], q_idx, prev_ring_f, false, is_det));
                }
            }

            // Final ring circumferential edges at rings[seg_count]
            let r_last = &rings[seg_count];
            let last_det = detail_rings.contains(&seg_count);
            for i in 0..8 {
                let next = (i + 1) % 8;
                let q_idx = base_q + (seg_count - 1) * 8 + i;
                edges.push((r_last[i], r_last[next], q_idx, end_cap_q[i], false, last_det));
            }
        };

        // 1. Sculpted Palm & Metacarpal Body (shifted toward front roof edge, bottom cleanly above CRT roof)
        let palm_stations = [
            (hand_pt(-0.60, 0.088, 0.365), 0.068, 0.175), // Clean capped wrist crease
            (hand_pt(-0.44, 0.090, 0.378), 0.078, 0.195), // Carpal / heel fullness
            (hand_pt(-0.25, 0.084, 0.384), 0.074, 0.194), // Broad thenar/hypothenar palm
            (hand_pt(-0.07, 0.076, 0.376), 0.066, 0.192), // Metacarpal arch
            (hand_pt(0.07, 0.064, 0.372), 0.054, 0.184),  // Dorsal knuckle ridge
        ];
        let palm_rings = build_rings(&palm_stations, Vec3::new(0.0, 0.0, 1.0));
        // Subtle front/top contour ridge (bits 1=front-top, 2=top, 7=front-bot)
        add_tube(&palm_rings, true, true, (1 << 1) | (1 << 7), &[1, 3]);

        // 2. Thumb — foreground digit, dorsal face & thumbnail facing user (+Z), clearing zf = 0.58 cleanly at ~25°
        let thumb_stations = [
            (hand_pt(-0.38, 0.078, 0.548), 0.056, 0.052),                         // Thenar root
            (hand_pt(-0.24, 0.072, 0.602), 0.052, 0.048),                         // CMC saddle (clears front lip)
            (hand_pt(-0.12, 0.056, 0.638), 0.047, 0.044),                         // MCP knuckle (z_back = 0.594 > 0.58)
            (hand_pt(0.04, 0.056 - 0.075 * thumb_dip, 0.652), 0.042, 0.040),      // IP joint (~25 deg slope)
            (hand_pt(0.18, 0.056 - 0.140 * thumb_dip, 0.656), 0.036, 0.034),      // Distal thumb pad
            (hand_pt(0.222, 0.056 - 0.160 * thumb_dip, 0.654), 0.019, 0.018),     // Rounded fingertip dome
        ];
        // Slightly tilt V_hint upward (+0.18 Y, +1.0 Z) so dorsal surface reads clearly toward user
        let thumb_rings = build_rings(&thumb_stations, Vec3::new(0.0, 0.18, 1.0).normalized());
        add_tube(&thumb_rings, true, true, (1 << 0) | (1 << 2) | (1 << 6), &[2, 3]);

        // 3. Four Fingers (Index, Middle, Ring, Pinky) with fluid finger-lag articulation & clean roof clearance
        let add_finger = |add_tube_fn: &mut dyn FnMut(&[[Vec3; 8]], bool, bool, u8, &[usize]),
                          z_pos: f32,
                          mcp_x: f32,
                          len: f32,
                          r_base: f32,
                          y_mcp: f32| {
            let pip_x = mcp_x + len * 0.38;
            let dip_x = mcp_x + len * 0.69;
            let tip_x = mcp_x + len * 0.93;
            let dome_x = mcp_x + len;
            let lag1 = finger_lag * len * 0.24;
            let lag2 = finger_lag * len * 0.48;
            let lag3 = finger_lag * len * 0.72;
            let stations = [
                (hand_pt(mcp_x, y_mcp, z_pos), r_base, r_base * 0.94),
                (hand_pt(pip_x, y_mcp - 0.004 + lag1, z_pos), r_base * 0.87, r_base * 0.84),
                (hand_pt(dip_x, y_mcp - 0.007 + lag2, z_pos), r_base * 0.76, r_base * 0.74),
                (hand_pt(tip_x, y_mcp - 0.010 + lag3, z_pos), r_base * 0.64, r_base * 0.62),
                (hand_pt(dome_x, y_mcp - 0.012 + lag3 * 1.04, z_pos), r_base * 0.30, r_base * 0.29),
            ];
            let rings = build_rings(&stations, Vec3::new(0.0, 0.0, 1.0));
            add_tube_fn(&rings, false, true, 1 << 2, &[1, 2]);
        };

        // Index (z = 0.525), Middle (z = 0.422, longest), Ring (z = 0.320), Pinky (z = 0.228)
        add_finger(&mut add_tube, 0.525, 0.05, 0.54, 0.043, 0.058);
        add_finger(&mut add_tube, 0.422, 0.08, 0.61, 0.045, 0.062);
        add_finger(&mut add_tube, 0.320, 0.04, 0.52, 0.041, 0.056);
        add_finger(&mut add_tube, 0.228, -0.02, 0.38, 0.035, 0.048);

        // Evaluate every quad against camera, emit dark obsidian occluder fill, and collect 2D depth triangles
        let mut front_mask = vec![false; quads.len()];
        let mut occ_quads: Vec<(usize, [(f32, f32, f32); 4], f32, f32, f32, f32)> = Vec::with_capacity(quads.len());

        for (qi, q) in quads.iter().enumerate() {
            if self.eval_face(q).is_none() {
                continue;
            }
            front_mask[qi] = true;
            let qc = Vec3::new(
                0.25 * (q[0].x + q[1].x + q[2].x + q[3].x),
                0.25 * (q[0].y + q[1].y + q[2].y + q[3].y),
                0.25 * (q[0].z + q[1].z + q[2].z + q[3].z),
            );

            let mut pv = [(0.0_f32, 0.0_f32, 0.0_f32); 4];
            let mut min_x = f32::INFINITY;
            let mut max_x = f32::NEG_INFINITY;
            let mut min_y = f32::INFINITY;
            let mut max_y = f32::NEG_INFINITY;
            for (vi, &p) in q.iter().enumerate() {
                let (cx, cy, cz) = self.to_cam(p);
                let (sx, sy) = self.project_cam(cx, cy, cz, view_w, view_h);
                pv[vi] = (sx, sy, cz);
                min_x = min_x.min(sx);
                max_x = max_x.max(sx);
                min_y = min_y.min(sy);
                max_y = max_y.max(sy);
            }
            occ_quads.push((qi, pv, min_x, max_x, min_y, max_y));

            if !Self::point_occluded_by_crt(cam_w, qc) {
                let _ = write!(
                    hand_fill,
                    "M {:.1} {:.1} L {:.1} {:.1} L {:.1} {:.1} L {:.1} {:.1} Z ",
                    pv[0].0, pv[0].1, pv[1].0, pv[1].1, pv[2].0, pv[2].1, pv[3].0, pv[3].1
                );
            }
        }

        let is_occluded_by_hand = |sx: f32, sy: f32, cz: f32, skip0: Option<usize>, skip1: Option<usize>| -> bool {
            let tri_depth = |a: (f32, f32, f32), b: (f32, f32, f32), c: (f32, f32, f32)| -> Option<f32> {
                let denom = (b.1 - c.1) * (a.0 - c.0) + (c.0 - b.0) * (a.1 - c.1);
                if denom.abs() < 1e-4 {
                    return None;
                }
                let inv = 1.0 / denom;
                let w0 = ((b.1 - c.1) * (sx - c.0) + (c.0 - b.0) * (sy - c.1)) * inv;
                let w1 = ((c.1 - a.1) * (sx - c.0) + (a.0 - c.0) * (sy - c.1)) * inv;
                let w2 = 1.0 - w0 - w1;
                if w0 >= -1e-3 && w1 >= -1e-3 && w2 >= -1e-3 {
                    Some(w0 * a.2 + w1 * b.2 + w2 * c.2)
                } else {
                    None
                }
            };

            for &(qi, pv, x0, x1, y0, y1) in &occ_quads {
                if Some(qi) == skip0 || Some(qi) == skip1 {
                    continue;
                }
                if sx < x0 || sx > x1 || sy < y0 || sy > y1 {
                    continue;
                }
                if let Some(qz) = tri_depth(pv[0], pv[1], pv[2]) {
                    if qz < cz - 0.014 {
                        return true;
                    }
                }
                if let Some(qz) = tri_depth(pv[0], pv[2], pv[3]) {
                    if qz < cz - 0.014 {
                        return true;
                    }
                }
            }
            false
        };

        let push_hand_seg_occluded = |buf: &mut String, a: Vec3, b: Vec3, skip0: Option<usize>, skip1: Option<usize>| {
            let subs = 6;
            for s in 0..subs {
                let f0 = s as f32 / subs as f32;
                let f1 = (s + 1) as f32 / subs as f32;
                let p0 = Vec3::new(a.x + (b.x - a.x) * f0, a.y + (b.y - a.y) * f0, a.z + (b.z - a.z) * f0);
                let p1 = Vec3::new(a.x + (b.x - a.x) * f1, a.y + (b.y - a.y) * f1, a.z + (b.z - a.z) * f1);
                let mid = Vec3::new(0.5 * (p0.x + p1.x), 0.5 * (p0.y + p1.y), 0.5 * (p0.z + p1.z));
                let (cx, cy, cz) = self.to_cam(mid);
                if cz < Self::NEAR_PLANE || cz > Self::FAR_PLANE {
                    continue;
                }
                let (sx, sy) = self.project_cam(cx, cy, cz, view_w, view_h);
                if Self::point_occluded_by_crt(cam_w, mid) || is_occluded_by_hand(sx, sy, cz, skip0, skip1) {
                    continue;
                }
                self.push_seg(buf, p0, p1, view_w, view_h);
            }
        };

        // Emit exact silhouette edges & visible ridges/joint details
        for &(a, b, f0, f1, force_wire, is_detail) in &edges {
            let is_sil = match f1 {
                Some(j) => front_mask[f0] != front_mask[j],
                None => front_mask[f0],
            };
            let any_front = front_mask[f0] || f1.map_or(false, |j| front_mask[j]);
            if is_sil || (force_wire && any_front) {
                push_hand_seg_occluded(hand_wire, a, b, Some(f0), f1);
            } else if is_detail && any_front {
                push_hand_seg_occluded(hand_detail, a, b, Some(f0), f1);
            }
        }

        // Dorsal thumbnail facing user (+Z) on the ~25° descending thumb tip
        let nail_y0 = 0.056 - 0.102 * thumb_dip + 0.008;
        let nail_y1 = 0.056 - 0.142 * thumb_dip + 0.004;
        let nail_ym = 0.5 * (nail_y0 + nail_y1);
        let nail_z = 0.694;
        let thumb_nail = [
            hand_pt(0.108, nail_y0 + 0.014, nail_z),
            hand_pt(0.180, nail_y1 + 0.013, nail_z),
            hand_pt(0.194, nail_ym + 0.002, nail_z + 0.002),
            hand_pt(0.182, nail_y1 - 0.013, nail_z),
            hand_pt(0.108, nail_y0 - 0.012, nail_z),
            hand_pt(0.100, nail_ym + 0.002, nail_z + 0.002),
        ];
        for i in 0..thumb_nail.len() {
            let next = (i + 1) % thumb_nail.len();
            push_hand_seg_occluded(hand_wire, thumb_nail[i], thumb_nail[next], None, None);
        }

        // Subtle dorsal metacarpal tendon lines on top back of hand
        for &(tx0, tx1, tz) in &[(-0.35_f32, 0.00_f32, 0.49_f32), (-0.36, 0.02, 0.40), (-0.35, 0.00, 0.31)] {
            push_hand_seg_occluded(
                hand_detail,
                hand_pt(tx0, 0.156, tz),
                hand_pt(tx1, 0.118, tz),
                None,
                None,
            );
        }

        // Faint monochrome slap impact arcs on the CRT roof right at impact (t = 0.27..0.42)
        if t >= 0.27 && t < 0.42 {
            let imp_u = (t - 0.27) / 0.15;
            let r_span = 0.14 + imp_u * 0.24;
            let iy = cy_top + 0.004;
            for &(sx, fx) in &[(-1.0_f32, -0.18_f32), (1.0, 0.28)] {
                let rx = fx + sx * r_span;
                push_hand_seg_occluded(
                    hand_detail,
                    Vec3::new(rx, iy, zf - 0.14),
                    Vec3::new(rx + sx * 0.06, iy, zf - 0.07),
                    None,
                    None,
                );
                push_hand_seg_occluded(
                    hand_detail,
                    Vec3::new(rx + sx * 0.06, iy, zf - 0.07),
                    Vec3::new(rx, iy, zf),
                    None,
                    None,
                );
            }
        }
    }

    fn hash01(mut x: u32) -> f32 {
        x ^= x << 13;
        x ^= x >> 17;
        x ^= x << 5;
        (x & 0xFFFF) as f32 / 65535.0
    }

    fn push_crt_static_burst(
        &self,
        screen_fx: &mut String,
        progress_t: f32,
        env: f32,
        frame_seed: u32,
        base_lines: f32,
        n_bands: u32,
        dome_pt: &impl Fn(f32, f32) -> Vec3,
        view_w: f32,
        view_h: f32,
    ) {
        let n_lines = (base_lines * env).round() as u32;
        for i in 0..n_lines {
            let s = frame_seed.wrapping_mul(2654435761).wrapping_add(i.wrapping_mul(374761393));
            let v = -0.88 + Self::hash01(s) * 1.76;
            let u_start = -0.92 + Self::hash01(s.wrapping_add(11)) * 1.30;
            let len = 0.14 + Self::hash01(s.wrapping_add(23)) * 0.44;
            let u_end = (u_start + len).min(0.92);
            let mut p0 = dome_pt(u_start, v);
            let mut p1 = dome_pt(u_end, v);
            p0.z += 0.005;
            p1.z += 0.005;
            self.push_seg(screen_fx, p0, p1, view_w, view_h);
        }
        for b in 0..n_bands {
            let s = frame_seed.wrapping_mul(1597334677).wrapping_add(b * 97);
            let v_band = -0.78 + ((progress_t * 4.5 + b as f32 * 0.37) % 1.0) * 1.56;
            for seg_i in 0..6 {
                let u0 = -0.92 + (seg_i as f32 / 6.0) * 1.84;
                let u1 = -0.92 + ((seg_i + 1) as f32 / 6.0) * 1.84;
                let j0 = (Self::hash01(s.wrapping_add(seg_i as u32 * 7)) - 0.5) * 0.04;
                let j1 = (Self::hash01(s.wrapping_add((seg_i as u32 + 1) * 7)) - 0.5) * 0.04;
                let mut p0 = dome_pt(u0, (v_band + j0).clamp(-0.92, 0.92));
                let mut p1 = dome_pt(u1, (v_band + j1).clamp(-0.92, 0.92));
                p0.z += 0.006;
                p1.z += 0.006;
                self.push_seg(screen_fx, p0, p1, view_w, view_h);
            }
        }
    }

    fn emit_retro_joystick(
        &self,
        joy_fill: &mut String,
        joy_wire: &mut String,
        joy_accent: &mut String,
        front_btn_quads: &mut Vec<(usize, [(f32, f32); 4])>,
        y_floor: f32,
        zf: f32,
        cam_w: Vec3,
        view_w: f32,
        view_h: f32,
    ) {
        let origin = if self.joy_fall_active {
            self.joy_pos
        } else {
            let t = self.joy_spawn_t.clamp(0.0, 1.0);
            let inv = 1.0 - t;
            let ease = 1.0 - inv * inv * inv;
            Vec3::new(
                0.0,
                -1.18 + (y_floor - (-1.18)) * ease,
                1.15 + (0.90 - 1.15) * ease,
            )
        };
        let pivot_y = 0.07_f32;
        let (rx, ry, rz) = (self.joy_rot.x, self.joy_rot.y, self.joy_rot.z);
        let (sx_r, cx_r) = rx.sin_cos();
        let (sy_r, cy_r) = ry.sin_cos();
        let (sz_r, cz_r) = rz.sin_cos();

        let rot_vec = |vx: f32, vy: f32, vz: f32| -> Vec3 {
            let y1 = vy * cx_r - vz * sx_r;
            let z1 = vy * sx_r + vz * cx_r;
            let x2 = vx * cy_r + z1 * sy_r;
            let z2 = -vx * sy_r + z1 * cy_r;
            let x3 = x2 * cz_r - y1 * sz_r;
            let y3 = x2 * sz_r + y1 * cz_r;
            Vec3::new(x3, y3, z2)
        };
        let joy_pt = |lx: f32, ly: f32, lz: f32| -> Vec3 {
            let r = rot_vec(lx, ly - pivot_y, lz);
            Vec3::new(origin.x + r.x, origin.y + pivot_y + r.y, origin.z + r.z)
        };

        // Cable linking joystick back into CRT deck (only while seated)
        if !self.joy_fall_active {
            let c0 = joy_pt(0.0, 0.055, -0.16);
            let c1 = Vec3::new(0.0, origin.y + 0.03, 0.68);
            let c2 = Vec3::new(0.0, y_floor + 0.04, zf);
            self.push_seg(joy_wire, c0, c1, view_w, view_h);
            self.push_seg(joy_wire, c1, c2, view_w, view_h);
        }

        // Sloped arcade base casing
        let (hx, hz, yf, yb) = (0.34_f32, 0.16_f32, 0.105_f32, 0.135_f32);
        let tlb = joy_pt(-hx, yb, -hz);
        let trb = joy_pt(hx, yb, -hz);
        let tlf = joy_pt(-hx, yf, hz);
        let trf = joy_pt(hx, yf, hz);
        let blb = joy_pt(-hx, 0.0, -hz);
        let brb = joy_pt(hx, 0.0, -hz);
        let blf = joy_pt(-hx, 0.0, hz);
        let brf = joy_pt(hx, 0.0, hz);

        let top_q = [tlb, tlf, trf, trb];
        let front_q = [tlf, blf, brf, trf];
        let right_q = [trf, brf, brb, trb];
        let left_q = [tlb, blb, blf, tlf];
        let back_q = [trb, brb, blb, tlb];
        let bot_q = [blf, blb, brb, brf];

        let mut visible_faces: Vec<(f32, [Vec3; 4])> = Vec::with_capacity(6);
        let top_vis = self.eval_face(&top_q).is_some();
        for q in [top_q, front_q, right_q, left_q, back_q, bot_q] {
            if let Some((avg_z, _)) = self.eval_face(&q) {
                visible_faces.push((avg_z, q));
            }
        }
        visible_faces.sort_by(|a, b| a.0.partial_cmp(&b.0).unwrap_or(std::cmp::Ordering::Equal));
        for (_, q) in &visible_faces {
            self.push_quad_filled(joy_fill, q, view_w, view_h);
            self.push_loop(joy_wire, q, view_w, view_h);
        }

        if top_vis {
            let slope_y = |lz: f32| -> f32 { yf + ((hz - lz) / (2.0 * hz)) * (yb - yf) };
            let plate = [
                joy_pt(-0.30, slope_y(-0.125) + 0.001, -0.125),
                joy_pt(-0.30, slope_y(0.125) + 0.001, 0.125),
                joy_pt(0.30, slope_y(0.125) + 0.001, 0.125),
                joy_pt(0.30, slope_y(-0.125) + 0.001, -0.125),
            ];
            self.push_loop(joy_wire, &plate, view_w, view_h);

            // Left arcade stick collar & micro-direction arrows
            let (sx0, sz0) = (-0.15_f32, 0.0_f32);
            let sy0 = slope_y(sz0) + 0.002;
            let mut collar = Vec::with_capacity(12);
            for k in 0..12 {
                let a = (k as f32 / 12.0) * 2.0 * PI;
                collar.push(joy_pt(sx0 + a.cos() * 0.068, sy0, sz0 + a.sin() * 0.056));
            }
            self.push_loop(joy_wire, &collar, view_w, view_h);
            // Tiny directional carets around collar
            self.push_seg(joy_wire, joy_pt(sx0 - 0.016, slope_y(-0.072), -0.072), joy_pt(sx0, slope_y(-0.090), -0.090), view_w, view_h);
            self.push_seg(joy_wire, joy_pt(sx0, slope_y(-0.090), -0.090), joy_pt(sx0 + 0.016, slope_y(-0.072), -0.072), view_w, view_h);
            self.push_seg(joy_wire, joy_pt(sx0 - 0.016, slope_y(0.072), 0.072), joy_pt(sx0, slope_y(0.090), 0.090), view_w, view_h);
            self.push_seg(joy_wire, joy_pt(sx0, slope_y(0.090), 0.090), joy_pt(sx0 + 0.016, slope_y(0.072), 0.072), view_w, view_h);
            self.push_seg(joy_wire, joy_pt(sx0 - 0.088, sy0, -0.014), joy_pt(sx0 - 0.106, sy0, 0.0), view_w, view_h);
            self.push_seg(joy_wire, joy_pt(sx0 - 0.106, sy0, 0.0), joy_pt(sx0 - 0.088, sy0, 0.014), view_w, view_h);
            self.push_seg(joy_wire, joy_pt(sx0 + 0.088, sy0, -0.014), joy_pt(sx0 + 0.106, sy0, 0.0), view_w, view_h);
            self.push_seg(joy_wire, joy_pt(sx0 + 0.106, sy0, 0.0), joy_pt(sx0 + 0.088, sy0, 0.014), view_w, view_h);

            // Tilted arcade shaft + glowing crimson wireframe ball-top
            let tip_lx = sx0 + self.stick_tilt_x * 0.068;
            let tip_ly = sy0 + 0.185 - (self.stick_tilt_x.abs() + self.stick_tilt_y.abs()) * 0.014;
            let tip_lz = sz0 + self.stick_tilt_y * 0.056;
            for (ox, oz) in [(-0.014_f32, 0.0_f32), (0.014, 0.0), (0.0, 0.014)] {
                self.push_seg(joy_wire, joy_pt(sx0 + ox, sy0, sz0 + oz), joy_pt(tip_lx + ox * 0.85, tip_ly, tip_lz + oz * 0.85), view_w, view_h);
            }
            let r_ball = 0.054_f32;
            let mut ring_eq = Vec::with_capacity(12);
            let mut ring_xy = Vec::with_capacity(12);
            let mut ring_zy = Vec::with_capacity(12);
            for k in 0..12 {
                let a = (k as f32 / 12.0) * 2.0 * PI;
                ring_eq.push(joy_pt(tip_lx + a.cos() * r_ball, tip_ly + r_ball * 0.25, tip_lz + a.sin() * r_ball));
                ring_xy.push(joy_pt(tip_lx + a.cos() * r_ball, tip_ly + r_ball * 0.25 + a.sin() * r_ball, tip_lz));
                ring_zy.push(joy_pt(tip_lx, tip_ly + r_ball * 0.25 + a.sin() * r_ball, tip_lz + a.cos() * r_ball));
            }
            self.push_loop(joy_accent, &ring_eq, view_w, view_h);
            self.push_loop(joy_accent, &ring_xy, view_w, view_h);
            self.push_loop(joy_accent, &ring_zy, view_w, view_h);

            // Right A & B arcade buttons + vector A/B engravings
            for (bx, bz, press, lbl) in [
                (0.09_f32, 0.036_f32, self.btn_a_press, "A"),
                (0.22_f32, -0.034_f32, self.btn_b_press, "B"),
            ] {
                let by_base = slope_y(bz) + 0.002;
                let bh = 0.028 * (1.0 - 0.65 * press.clamp(0.0, 1.0));
                let r_btn = 0.044_f32;
                let mut rim_bot = Vec::with_capacity(8);
                let mut rim_top = Vec::with_capacity(8);
                for k in 0..8 {
                    let a = (k as f32 / 8.0) * 2.0 * PI + PI / 8.0;
                    let px = bx + a.cos() * r_btn;
                    let pz = bz + a.sin() * r_btn * 0.85;
                    rim_bot.push(joy_pt(px, by_base, pz));
                    rim_top.push(joy_pt(px, by_base + bh, pz));
                }
                self.push_loop(joy_wire, &rim_bot, view_w, view_h);
                for k in 0..8 {
                    self.push_seg(joy_wire, rim_bot[k], rim_top[k], view_w, view_h);
                }
                // Fill top octagon plunger in crimson accent
                let mut cap_idx = 0;
                for p in &rim_top {
                    let sp = self.project(*p, view_w, view_h);
                    let _ = write!(joy_accent, "{} {:.1} {:.1} ", if cap_idx == 0 { "M" } else { "L" }, sp.0, sp.1);
                    cap_idx += 1;
                }
                joy_accent.push_str("Z ");
                self.push_loop(joy_accent, &rim_top, view_w, view_h);

                // Vector A/B label right below each button
                let u_w = rot_vec(1.0, 0.0, 0.0);
                let lz_lbl = bz + 0.056;
                let ly_lbl = slope_y(lz_lbl) + 0.002;
                let ly_top_lbl = slope_y(lz_lbl - 0.028) + 0.002;
                let v_top = joy_pt(bx - 0.012, ly_top_lbl, lz_lbl - 0.028);
                let v_bot = joy_pt(bx - 0.012, ly_lbl, lz_lbl);
                let v_w = Vec3::new(v_top.x - v_bot.x, v_top.y - v_bot.y, v_top.z - v_bot.z).normalized();
                self.push_plane_vector_text(
                    joy_wire,
                    lbl,
                    v_bot,
                    u_w,
                    v_w,
                    0.022,
                    0.028,
                    false,
                    cam_w,
                    view_w,
                    view_h,
                );
            }

            if self.snake.active && !self.joy_fall_active && self.view_mode == 0 {
                let q_up = [
                    joy_pt(-0.26, 0.28, -0.15),
                    joy_pt(-0.04, 0.28, -0.15),
                    joy_pt(-0.04, 0.16, -0.01),
                    joy_pt(-0.26, 0.16, -0.01),
                ];
                let q_dn = [
                    joy_pt(-0.26, 0.16, 0.01),
                    joy_pt(-0.04, 0.16, 0.01),
                    joy_pt(-0.04, 0.10, 0.16),
                    joy_pt(-0.26, 0.10, 0.16),
                ];
                let q_lt = [
                    joy_pt(-0.34, 0.24, -0.12),
                    joy_pt(-0.16, 0.24, -0.12),
                    joy_pt(-0.16, 0.12, 0.12),
                    joy_pt(-0.34, 0.12, 0.12),
                ];
                let q_rt = [
                    joy_pt(-0.14, 0.24, -0.12),
                    joy_pt(0.01, 0.24, -0.12),
                    joy_pt(0.01, 0.12, 0.12),
                    joy_pt(-0.14, 0.12, 0.12),
                ];
                let q_a = [
                    joy_pt(0.02, 0.15, -0.03),
                    joy_pt(0.16, 0.15, -0.03),
                    joy_pt(0.16, 0.12, 0.12),
                    joy_pt(0.02, 0.12, 0.12),
                ];
                let q_b = [
                    joy_pt(0.15, 0.16, -0.12),
                    joy_pt(0.29, 0.16, -0.12),
                    joy_pt(0.29, 0.13, 0.04),
                    joy_pt(0.15, 0.13, 0.04),
                ];
                front_btn_quads.push((10, self.project_quad_2d(&q_up, view_w, view_h)));
                front_btn_quads.push((11, self.project_quad_2d(&q_dn, view_w, view_h)));
                front_btn_quads.push((12, self.project_quad_2d(&q_lt, view_w, view_h)));
                front_btn_quads.push((13, self.project_quad_2d(&q_rt, view_w, view_h)));
                front_btn_quads.push((14, self.project_quad_2d(&q_a, view_w, view_h)));
                front_btn_quads.push((15, self.project_quad_2d(&q_b, view_w, view_h)));
            }
        }
    }

    fn emit_rear_cassette_shelf(&self, view_w: f32, view_h: f32) -> CrtProjectedLayers {
        const ROW_CAP: usize = 12;
        const PAGE_CAP: usize = 24;

        struct ShelfTapeBuckets {
            grey_fill: String,
            grey_accent: String,
            yellow_fill: String,
            yellow_accent: String,
            blue_fill: String,
            blue_accent: String,
            red_fill: String,
            red_accent: String,
            shade_light: String,
            shade_dark: String,
            user_text: String,
            cal_fill: String,
            cal_accent: String,
            cal_text: String,
            sel_fill: String,
            sel_accent: String,
            sel_text: String,
        }
        impl ShelfTapeBuckets {
            fn new() -> Self {
                Self {
                    grey_fill: String::with_capacity(1024),
                    grey_accent: String::with_capacity(1024),
                    yellow_fill: String::with_capacity(1024),
                    yellow_accent: String::with_capacity(1024),
                    blue_fill: String::with_capacity(2048),
                    blue_accent: String::with_capacity(2048),
                    red_fill: String::with_capacity(1024),
                    red_accent: String::with_capacity(1024),
                    shade_light: String::with_capacity(1024),
                    shade_dark: String::with_capacity(1024),
                    user_text: String::with_capacity(2048),
                    cal_fill: String::with_capacity(1024),
                    cal_accent: String::with_capacity(1024),
                    cal_text: String::with_capacity(1024),
                    sel_fill: String::with_capacity(512),
                    sel_accent: String::with_capacity(512),
                    sel_text: String::with_capacity(512),
                }
            }
            fn fill_buf(&mut self, is_sel: bool, is_cal: bool, tier: u8) -> &mut String {
                if is_sel {
                    &mut self.sel_fill
                } else if is_cal {
                    &mut self.cal_fill
                } else {
                    match tier {
                        1 => &mut self.grey_fill,
                        2 => &mut self.yellow_fill,
                        4 => &mut self.red_fill,
                        _ => &mut self.blue_fill,
                    }
                }
            }
            fn accent_buf(&mut self, is_sel: bool, is_cal: bool, tier: u8) -> &mut String {
                if is_sel {
                    &mut self.sel_accent
                } else if is_cal {
                    &mut self.cal_accent
                } else {
                    match tier {
                        1 => &mut self.grey_accent,
                        2 => &mut self.yellow_accent,
                        4 => &mut self.red_accent,
                        _ => &mut self.blue_accent,
                    }
                }
            }
        }
        let mut grid_inner = String::with_capacity(1024);
        let grid_outer = String::new();
        let mut back_edges = String::with_capacity(512);
        let mut faces_list: Vec<(f32, u8, [(f32, f32); 4])> = Vec::with_capacity(96);
        let mut faces_deck = String::with_capacity(1024);
        let mut tape_buckets = ShelfTapeBuckets::new();
        let mut shelf_sel_tier: i32 = 0;
        let mut shelf_sel_shade: i32 = 0;
        let mut hatch_lines = String::with_capacity(6144);
        let mut cab = String::with_capacity(2048);
        let mut spec = String::with_capacity(512);
        let ctrl = String::new();
        let mut engravings = String::with_capacity(4096);
        let mut accent = String::with_capacity(1024);
        let mut shelf_quads: Vec<(usize, [(f32, f32); 4])> = Vec::with_capacity(PAGE_CAP);

        let shelf_pt = |sx: f32, sy: f32, sz: f32| -> Vec3 { Vec3::new(-sx, sy, -sz) };
        let cam_w = self.camera_world_pos();

        // Calibrated 15 mm wall/plank thickness & always-2-tier rack geometry (+sz faces camera at yaw = PI)
        let y_floor = -0.82_f32;
        let mm20 = 20.0 / 180.0;
        let wall_t = 15.0 / 180.0; // Slim 15 mm planks and side walls (~0.0833 units)

        let cal_n = self.shelf_cal_count.min(3).min(self.shelf_labels.len());
        let user_cap = PAGE_CAP.saturating_sub(cal_n).max(1);
        let user_total = self.shelf_labels.len().saturating_sub(cal_n);
        let user_start = cal_n + self.shelf_page.saturating_mul(user_cap).min(user_total);
        let user_end = (user_start + user_cap).min(self.shelf_labels.len());
        let active_sel = self.shelf_selected.filter(|&idx| idx < self.shelf_labels.len());

        let ix0 = -1.03_f32;
        let ix1 = 1.03_f32;
        let sx0 = ix0 - wall_t;
        let sx1 = ix1 + wall_t;
        let sy_bot = -0.72_f32;
        let sz_back = -0.28_f32;
        let sz_front = 0.14_f32;
        let plank_ys = [sy_bot, -0.070_f32]; // Base plank + mid divider plank (always 2 tiers)
        let y_cap_bot = 0.580_f32;
        let sy_top = y_cap_bot + wall_t; // 0.6633

        // Floor perspective bed under desk/rack, strictly ray-clipped behind the 2-tier rack silhouette
        let shelf_occludes_floor = |p: Vec3| -> bool {
            Self::ray_hits_aabb(
                cam_w,
                p,
                Vec3::new(-sx1, sy_bot, -sz_front),
                Vec3::new(-sx0, sy_top, -sz_back),
            )
        };
        for i in -12..=12 {
            let c = i as f32 * mm20;
            self.push_seg_clipped_with(
                &mut grid_inner,
                shelf_pt(c, y_floor, -1.2),
                shelf_pt(c, y_floor, 1.2),
                shelf_occludes_floor,
                view_w,
                view_h,
            );
            self.push_seg_clipped_with(
                &mut grid_inner,
                shelf_pt(-1.32, y_floor, c),
                shelf_pt(1.32, y_floor, c),
                shelf_occludes_floor,
                view_w,
                view_h,
            );
        }

        let light_cfg = self.light_preset.config();

        // Inner backplate (solid dark surface; shaded ONLY along narrow top overhang shadow bands)
        let back_vis = self.collect_face(
            &mut faces_list,
            [
                shelf_pt(ix0, y_cap_bot, sz_back),
                shelf_pt(ix0, sy_bot + wall_t, sz_back),
                shelf_pt(ix1, sy_bot + wall_t, sz_back),
                shelf_pt(ix1, y_cap_bot, sz_back),
            ],
            true,
            view_w,
            view_h,
        );
        if back_vis && light_cfg.shade_top_overhang {
            let bay_h = 0.567_f32;
            let band_h = bay_h * light_cfg.band_frac;
            for &y_top_b in &[y_cap_bot, plank_ys[1]] {
                let shadow_band = [
                    shelf_pt(ix0, y_top_b, sz_back),
                    shelf_pt(ix0, y_top_b - band_h, sz_back),
                    shelf_pt(ix1, y_top_b - band_h, sz_back),
                    shelf_pt(ix1, y_top_b, sz_back),
                ];
                self.push_quad_parallel_shade(&mut hatch_lines, &shadow_band, None, false, cam_w, view_w, view_h);
            }
        }

        // Left 15 mm solid side wall: outer (-X), inner (+X), and 15 mm front edge strip (+Z)
        let left_outer_vis = self.collect_face(
            &mut faces_list,
            [
                shelf_pt(sx0, sy_top, sz_back),
                shelf_pt(sx0, sy_top, sz_front),
                shelf_pt(sx0, sy_bot, sz_front),
                shelf_pt(sx0, sy_bot, sz_back),
            ],
            false,
            view_w,
            view_h,
        );
        let left_inner_vis = self.collect_face(
            &mut faces_list,
            [
                shelf_pt(ix0, y_cap_bot, sz_front),
                shelf_pt(ix0, y_cap_bot, sz_back),
                shelf_pt(ix0, sy_bot + wall_t, sz_back),
                shelf_pt(ix0, sy_bot + wall_t, sz_front),
            ],
            true,
            view_w,
            view_h,
        );
        if left_inner_vis && light_cfg.shade_left_inner {
            let z_band = sz_back + (sz_front - sz_back) * 0.55;
            let left_corner_band = [
                shelf_pt(ix0, y_cap_bot, z_band),
                shelf_pt(ix0, y_cap_bot, sz_back),
                shelf_pt(ix0, sy_bot + wall_t, sz_back),
                shelf_pt(ix0, sy_bot + wall_t, z_band),
            ];
            self.push_quad_parallel_shade(&mut hatch_lines, &left_corner_band, None, false, cam_w, view_w, view_h);
        }
        self.collect_face(
            &mut faces_list,
            [
                shelf_pt(sx0, y_cap_bot, sz_front),
                shelf_pt(sx0, sy_bot, sz_front),
                shelf_pt(ix0, sy_bot, sz_front),
                shelf_pt(ix0, y_cap_bot, sz_front),
            ],
            false,
            view_w,
            view_h,
        );

        // Right 15 mm solid side wall: outer (+X), inner (-X), and 15 mm front edge strip (+Z)
        let right_outer_vis = self.collect_face(
            &mut faces_list,
            [
                shelf_pt(sx1, sy_top, sz_front),
                shelf_pt(sx1, sy_top, sz_back),
                shelf_pt(sx1, sy_bot, sz_back),
                shelf_pt(sx1, sy_bot, sz_front),
            ],
            false,
            view_w,
            view_h,
        );
        let right_inner_vis = self.collect_face(
            &mut faces_list,
            [
                shelf_pt(ix1, y_cap_bot, sz_back),
                shelf_pt(ix1, y_cap_bot, sz_front),
                shelf_pt(ix1, sy_bot + wall_t, sz_front),
                shelf_pt(ix1, sy_bot + wall_t, sz_back),
            ],
            true,
            view_w,
            view_h,
        );
        if right_inner_vis && light_cfg.shade_right_inner {
            let z_band = sz_back + (sz_front - sz_back) * 0.55;
            let right_corner_band = [
                shelf_pt(ix1, y_cap_bot, sz_back),
                shelf_pt(ix1, y_cap_bot, z_band),
                shelf_pt(ix1, sy_bot + wall_t, z_band),
                shelf_pt(ix1, sy_bot + wall_t, sz_back),
            ];
            self.push_quad_parallel_shade(&mut hatch_lines, &right_corner_band, None, false, cam_w, view_w, view_h);
        }
        self.collect_face(
            &mut faces_list,
            [
                shelf_pt(ix1, y_cap_bot, sz_front),
                shelf_pt(ix1, sy_bot, sz_front),
                shelf_pt(sx1, sy_bot, sz_front),
                shelf_pt(sx1, y_cap_bot, sz_front),
            ],
            false,
            view_w,
            view_h,
        );

        // 15 mm solid top cap & base underside
        let top_vis = self.collect_face(
            &mut faces_list,
            [
                shelf_pt(sx0, sy_top, sz_front),
                shelf_pt(sx1, sy_top, sz_front),
                shelf_pt(sx1, sy_top, sz_back),
                shelf_pt(sx0, sy_top, sz_back),
            ],
            false,
            view_w,
            view_h,
        );
        let bot_vis = self.collect_face(
            &mut faces_list,
            [
                shelf_pt(sx0, sy_bot, sz_back),
                shelf_pt(sx1, sy_bot, sz_back),
                shelf_pt(sx1, sy_bot, sz_front),
                shelf_pt(sx0, sy_bot, sz_front),
            ],
            true,
            view_w,
            view_h,
        );
        let cap_ceil_q = [
            shelf_pt(ix0, y_cap_bot, sz_back),
            shelf_pt(ix1, y_cap_bot, sz_back),
            shelf_pt(ix1, y_cap_bot, sz_front),
            shelf_pt(ix0, y_cap_bot, sz_front),
        ];
        if self.collect_face(&mut faces_list, cap_ceil_q, true, view_w, view_h) {
            self.push_quad_parallel_shade(&mut hatch_lines, &cap_ceil_q, None, false, cam_w, view_w, view_h);
        }
        self.collect_face(
            &mut faces_list,
            [
                shelf_pt(sx0, sy_top, sz_front),
                shelf_pt(sx0, y_cap_bot, sz_front),
                shelf_pt(sx1, y_cap_bot, sz_front),
                shelf_pt(sx1, sy_top, sz_front),
            ],
            false,
            view_w,
            view_h,
        );

        // 15 mm solid shelf planks (base plank + mid divider plank)
        for &py in &plank_ys {
            let p_top = py + wall_t;
            let plank_top_vis = self.collect_face(
                &mut faces_list,
                [
                    shelf_pt(ix0, p_top, sz_front),
                    shelf_pt(ix1, p_top, sz_front),
                    shelf_pt(ix1, p_top, sz_back),
                    shelf_pt(ix0, p_top, sz_back),
                ],
                false,
                view_w,
                view_h,
            );
            self.collect_face(
                &mut faces_list,
                [
                    shelf_pt(ix0, p_top, sz_front),
                    shelf_pt(ix0, py, sz_front),
                    shelf_pt(ix1, py, sz_front),
                    shelf_pt(ix1, p_top, sz_front),
                ],
                false,
                view_w,
                view_h,
            );
            if py > sy_bot + 0.01 {
                let plank_under_q = [
                    shelf_pt(ix0, py, sz_back),
                    shelf_pt(ix1, py, sz_back),
                    shelf_pt(ix1, py, sz_front),
                    shelf_pt(ix0, py, sz_front),
                ];
                if self.collect_face(&mut faces_list, plank_under_q, true, view_w, view_h) {
                    self.push_quad_parallel_shade(&mut hatch_lines, &plank_under_q, None, false, cam_w, view_w, view_h);
                }
            }
            self.push_loop(
                &mut cab,
                &[
                    shelf_pt(ix0, p_top, sz_front),
                    shelf_pt(ix1, p_top, sz_front),
                    shelf_pt(ix1, py, sz_front),
                    shelf_pt(ix0, py, sz_front),
                ],
                view_w,
                view_h,
            );
            if plank_top_vis {
                self.push_seg(&mut back_edges, shelf_pt(ix0, p_top, sz_back), shelf_pt(ix1, p_top, sz_back), view_w, view_h);
            }
            self.push_seg(&mut spec, shelf_pt(ix0, p_top, sz_front), shelf_pt(ix1, p_top, sz_front), view_w, view_h);
        }

        // Backface-culled outer perimeter wireframes (never bleed rear edges through wood or cassettes)
        self.push_loop(
            &mut cab,
            &[
                shelf_pt(sx0, sy_top, sz_front),
                shelf_pt(sx1, sy_top, sz_front),
                shelf_pt(sx1, sy_bot, sz_front),
                shelf_pt(sx0, sy_bot, sz_front),
            ],
            view_w,
            view_h,
        );
        if left_outer_vis || top_vis {
            self.push_seg(&mut cab, shelf_pt(sx0, sy_top, sz_front), shelf_pt(sx0, sy_top, sz_back), view_w, view_h);
        }
        if right_outer_vis || top_vis {
            self.push_seg(&mut cab, shelf_pt(sx1, sy_top, sz_front), shelf_pt(sx1, sy_top, sz_back), view_w, view_h);
        }
        if left_outer_vis || bot_vis {
            self.push_seg(&mut cab, shelf_pt(sx0, sy_bot, sz_front), shelf_pt(sx0, sy_bot, sz_back), view_w, view_h);
        }
        if right_outer_vis || bot_vis {
            self.push_seg(&mut cab, shelf_pt(sx1, sy_bot, sz_front), shelf_pt(sx1, sy_bot, sz_back), view_w, view_h);
        }
        if top_vis {
            self.push_seg(&mut cab, shelf_pt(sx0, sy_top, sz_back), shelf_pt(sx1, sy_top, sz_back), view_w, view_h);
        }
        if bot_vis {
            self.push_seg(&mut cab, shelf_pt(sx0, sy_bot, sz_back), shelf_pt(sx1, sy_bot, sz_back), view_w, view_h);
        }
        if left_outer_vis {
            self.push_seg(&mut cab, shelf_pt(sx0, sy_top, sz_back), shelf_pt(sx0, sy_bot, sz_back), view_w, view_h);
        }
        if right_outer_vis {
            self.push_seg(&mut cab, shelf_pt(sx1, sy_top, sz_back), shelf_pt(sx1, sy_bot, sz_back), view_w, view_h);
        }

        // Front 15 mm inner wall edges + hidden-layer rear seams (behind shelf faces & cassettes)
        for x in [ix0, ix1] {
            self.push_seg(&mut cab, shelf_pt(x, sy_bot, sz_front), shelf_pt(x, y_cap_bot, sz_front), view_w, view_h);
            self.push_seg(&mut back_edges, shelf_pt(x, y_cap_bot, sz_front), shelf_pt(x, y_cap_bot, sz_back), view_w, view_h);
            self.push_seg(&mut back_edges, shelf_pt(x, sy_bot + wall_t, sz_back), shelf_pt(x, y_cap_bot, sz_back), view_w, view_h);
        }
        self.push_seg(&mut cab, shelf_pt(sx0, y_cap_bot, sz_front), shelf_pt(sx1, y_cap_bot, sz_front), view_w, view_h);
        self.push_seg(&mut back_edges, shelf_pt(ix0, y_cap_bot, sz_back), shelf_pt(ix1, y_cap_bot, sz_back), view_w, view_h);
        self.push_seg(&mut spec, shelf_pt(sx0, sy_top, sz_front), shelf_pt(sx1, sy_top, sz_front), view_w, view_h);

        self.push_plane_vector_text(
            &mut engravings,
            "MINI ALBUMS // EXPORT",
            shelf_pt(-0.62, y_cap_bot + 0.020, sz_front + 0.002),
            Vec3::new(-1.0, 0.0, 0.0),
            Vec3::new(0.0, 1.0, 0.0),
            0.024,
            0.040,
            false,
            cam_w,
            view_w,
            view_h,
        );

        // Dynamic 3D Slim Cassettes across Always-2-Tier Rack: 3 permanent Calibration tapes (bottom-left) + user Export WAVs
        let mut visible_slots: Vec<(usize, usize, usize, bool)> = Vec::with_capacity(PAGE_CAP);
        for c in 0..cal_n {
            visible_slots.push((c, 0, c, true));
        }
        let bot_user_cap = ROW_CAP.saturating_sub(cal_n);
        for (u, idx) in (user_start..user_end).enumerate() {
            let (row, col) = if u < bot_user_cap {
                (0, cal_n + u)
            } else {
                (1, u - bot_user_cap)
            };
            visible_slots.push((idx, row, col, false));
        }

        if user_total == 0 {
            self.push_plane_vector_text(
                &mut engravings,
                "NO EXPORT .WAV",
                shelf_pt(-0.14, -0.36, 0.04),
                Vec3::new(-1.0, 0.0, 0.0),
                Vec3::new(0.0, 1.0, 0.0),
                0.026,
                0.044,
                false,
                cam_w,
                view_w,
                view_h,
            );
        }

        if !visible_slots.is_empty() {
            let mut idx_list: Vec<(usize, usize, usize, bool, f32)> = visible_slots
                .iter()
                .map(|&(i, row, col, is_cal)| {
                    let slide = self.shelf_slides.get(i).copied().unwrap_or(0.0);
                    let cx = -0.924 + col as f32 * 0.168;
                    let cy_mid = if row == 0 { -0.363 } else { 0.287 };
                    let cz_f = sz_front - 0.02 + 0.34 * slide;
                    let (_, _, cam_z) = self.to_cam(shelf_pt(cx, cy_mid, cz_f));
                    (i, row, col, is_cal, cam_z)
                })
                .collect();
            // Tighter back-to-front painter's depth sort: farthest first, closest after, slid-out selected last
            idx_list.sort_by(|&(ai, _, _, _, az), &(bi, _, _, _, bz)| {
                let a_sel = if active_sel == Some(ai) { 1 } else { 0 };
                let b_sel = if active_sel == Some(bi) { 1 } else { 0 };
                a_sel
                    .cmp(&b_sel)
                    .then_with(|| bz.partial_cmp(&az).unwrap_or(std::cmp::Ordering::Equal))
            });

            for (i, row, col, is_cal, _) in idx_list {
                let slide = self.shelf_slides.get(i).copied().unwrap_or(0.0);
                let vis = self.shelf_visuals.get(i).copied().unwrap_or(ShelfTapeVisual {
                    tier: if is_cal { 0 } else { 3 },
                    variant_hash: 0,
                });
                let shade_idx = (vis.variant_hash % 3) as i32;
                let stripe_style = (vis.variant_hash >> 2) % 4;
                let tick_count = 1 + ((vis.variant_hash >> 4) % 3) as usize;
                let is_sel = active_sel == Some(i);
                if is_sel {
                    shelf_sel_tier = if is_cal { 0 } else { vis.tier as i32 };
                    shelf_sel_shade = if is_cal { 0 } else { shade_idx };
                }

                let cx = -0.924 + col as f32 * 0.168;
                let cw = 0.120_f32;
                let cy0 = if row == 0 { -0.633_f32 } else { 0.017_f32 };
                let ch = 0.54_f32;
                let cz_f = sz_front - 0.02 + 0.34 * slide;
                let cz_b = cz_f - 0.28;
                let dy = 0.018 * slide;

                let x0 = cx - cw * 0.5;
                let x1 = cx + cw * 0.5;
                let y0 = cy0 + dy;
                let y1 = y0 + ch;

                let front_q = [
                    shelf_pt(x0, y1, cz_f),
                    shelf_pt(x0, y0, cz_f),
                    shelf_pt(x1, y0, cz_f),
                    shelf_pt(x1, y1, cz_f),
                ];
                let top_q = [
                    shelf_pt(x0, y1, cz_f),
                    shelf_pt(x1, y1, cz_f),
                    shelf_pt(x1, y1, cz_b),
                    shelf_pt(x0, y1, cz_b),
                ];
                let side_r_q = [
                    shelf_pt(x1, y1, cz_f),
                    shelf_pt(x1, y0, cz_f),
                    shelf_pt(x1, y0, cz_b),
                    shelf_pt(x1, y1, cz_b),
                ];
                let side_l_q = [
                    shelf_pt(x0, y1, cz_b),
                    shelf_pt(x0, y0, cz_b),
                    shelf_pt(x0, y0, cz_f),
                    shelf_pt(x0, y1, cz_f),
                ];

                let top_vis = self.eval_face(&top_q).is_some();
                let right_vis = self.eval_face(&side_r_q).is_some();
                let left_vis = self.eval_face(&side_l_q).is_some();

                {
                    let fill_dst = tape_buckets.fill_buf(is_sel, is_cal, vis.tier);
                    if top_vis {
                        self.push_quad_filled(fill_dst, &top_q, view_w, view_h);
                    }
                    if right_vis {
                        self.push_quad_filled(fill_dst, &side_r_q, view_w, view_h);
                    }
                    if left_vis {
                        self.push_quad_filled(fill_dst, &side_l_q, view_w, view_h);
                    }
                    self.push_quad_filled(fill_dst, &front_q, view_w, view_h);
                }

                if !is_sel && !is_cal && shade_idx != 0 {
                    let shade_dst = if shade_idx == 1 {
                        &mut tape_buckets.shade_light
                    } else {
                        &mut tape_buckets.shade_dark
                    };
                    if top_vis {
                        self.push_quad_filled(shade_dst, &top_q, view_w, view_h);
                    }
                    if right_vis {
                        self.push_quad_filled(shade_dst, &side_r_q, view_w, view_h);
                    }
                    if left_vis {
                        self.push_quad_filled(shade_dst, &side_l_q, view_w, view_h);
                    }
                    self.push_quad_filled(shade_dst, &front_q, view_w, view_h);
                }

                {
                    let acc_dst = tape_buckets.accent_buf(is_sel, is_cal, vis.tier);
                    if top_vis {
                        self.push_loop(acc_dst, &top_q, view_w, view_h);
                    }
                    if right_vis {
                        self.push_loop(acc_dst, &side_r_q, view_w, view_h);
                    }
                    if left_vis {
                        self.push_loop(acc_dst, &side_l_q, view_w, view_h);
                    }
                    self.push_loop(acc_dst, &front_q, view_w, view_h);
                }
                if is_sel {
                    self.push_loop(&mut accent, &front_q, view_w, view_h);
                }

                if is_cal {
                    // Calibration cassette dual stripe bands + index bars on spine
                    let acc_dst = tape_buckets.accent_buf(is_sel, true, 0);
                    for &(by0, by1) in &[(y1 - 0.068, y1 - 0.022), (y0 + 0.022, y0 + 0.068)] {
                        let band = [
                            shelf_pt(x0 + 0.010, by1, cz_f + 0.001),
                            shelf_pt(x0 + 0.010, by0, cz_f + 0.001),
                            shelf_pt(x1 - 0.010, by0, cz_f + 0.001),
                            shelf_pt(x1 - 0.010, by1, cz_f + 0.001),
                        ];
                        self.push_quad_filled(acc_dst, &band, view_w, view_h);
                    }
                    for tick in 0..=i {
                        let tx = x0 + 0.022 + tick as f32 * 0.026;
                        self.push_seg(
                            acc_dst,
                            shelf_pt(tx, y0 + 0.084, cz_f + 0.002),
                            shelf_pt(tx, y0 + 0.112, cz_f + 0.002),
                            view_w,
                            view_h,
                        );
                    }
                } else {
                    // Deterministic persistent per-tape stripe & notch geometry inside trim zones
                    let acc_dst = tape_buckets.accent_buf(is_sel, false, vis.tier);
                    let emit_band = |dst: &mut String, bx0: f32, bx1: f32, by0: f32, by1: f32| {
                        let band = [
                            shelf_pt(bx0, by1, cz_f + 0.001),
                            shelf_pt(bx0, by0, cz_f + 0.001),
                            shelf_pt(bx1, by0, cz_f + 0.001),
                            shelf_pt(bx1, by1, cz_f + 0.001),
                        ];
                        self.push_quad_filled(dst, &band, view_w, view_h);
                    };
                    match stripe_style {
                        0 => {
                            emit_band(acc_dst, x0 + 0.010, x1 - 0.010, y1 - 0.062, y1 - 0.022);
                            emit_band(acc_dst, x0 + 0.010, x1 - 0.010, y0 + 0.022, y0 + 0.056);
                        }
                        1 => {
                            emit_band(acc_dst, x0 + 0.010, x1 - 0.010, y1 - 0.074, y1 - 0.018);
                            self.push_seg(
                                acc_dst,
                                shelf_pt(x0 + 0.012, y0 + 0.036, cz_f + 0.002),
                                shelf_pt(x1 - 0.012, y0 + 0.036, cz_f + 0.002),
                                view_w,
                                view_h,
                            );
                        }
                        2 => {
                            for &ty in &[y1 - 0.030, y1 - 0.054] {
                                self.push_seg(
                                    acc_dst,
                                    shelf_pt(x0 + 0.010, ty, cz_f + 0.002),
                                    shelf_pt(x1 - 0.010, ty, cz_f + 0.002),
                                    view_w,
                                    view_h,
                                );
                            }
                            emit_band(acc_dst, x0 + 0.050, x1 - 0.010, y0 + 0.020, y0 + 0.058);
                        }
                        _ => {
                            emit_band(acc_dst, x0 + 0.010, x0 + 0.024, y0 + 0.024, y1 - 0.024);
                            emit_band(acc_dst, x0 + 0.010, x1 - 0.010, y1 - 0.044, y1 - 0.020);
                        }
                    }

                    if vis.tier == 1 {
                        // Corrupt / invalid WAV fault cross in lower trim bay
                        self.push_seg(
                            acc_dst,
                            shelf_pt(x0 + 0.028, y0 + 0.022, cz_f + 0.002),
                            shelf_pt(x1 - 0.028, y0 + 0.062, cz_f + 0.002),
                            view_w,
                            view_h,
                        );
                        self.push_seg(
                            acc_dst,
                            shelf_pt(x1 - 0.028, y0 + 0.022, cz_f + 0.002),
                            shelf_pt(x0 + 0.028, y0 + 0.062, cz_f + 0.002),
                            view_w,
                            view_h,
                        );
                    } else {
                        for tick in 0..tick_count {
                            let tx = x0 + 0.024 + tick as f32 * 0.026;
                            self.push_seg(
                                acc_dst,
                                shelf_pt(tx, y0 + 0.068, cz_f + 0.002),
                                shelf_pt(tx, y0 + 0.088, cz_f + 0.002),
                                view_w,
                                view_h,
                            );
                        }
                    }
                }

                // Sideways spine label reading top-to-bottom on the slim front spine face
                let lbl = &self.shelf_labels[i];
                let text_dst = if is_sel {
                    &mut tape_buckets.sel_text
                } else if is_cal {
                    &mut tape_buckets.cal_text
                } else {
                    &mut tape_buckets.user_text
                };
                let label_y_start = y1 - 0.095;
                self.push_plane_vector_text(
                    text_dst,
                    lbl,
                    shelf_pt(cx - 0.025, label_y_start, cz_f + 0.002),
                    Vec3::new(0.0, -1.0, 0.0),
                    Vec3::new(-1.0, 0.0, 0.0),
                    0.022,
                    0.050,
                    false,
                    cam_w,
                    view_w,
                    view_h,
                );

                // Side tape-reel details when cassette slides out of the shelf
                if slide > 0.15 {
                    let face_x = if cx >= 0.0 { x0 } else { x1 };
                    let zm = 0.5 * (cz_f + cz_b);
                    let reel_acc = tape_buckets.accent_buf(is_sel, is_cal, vis.tier);
                    for ry in [y0 + 0.16, y1 - 0.16] {
                        let mut reel = Vec::with_capacity(8);
                        for k in 0..8 {
                            let a = (k as f32 / 8.0) * 2.0 * PI;
                            reel.push(shelf_pt(face_x, ry + a.sin() * 0.055, zm + a.cos() * 0.055));
                        }
                        self.push_loop(reel_acc, &reel, view_w, view_h);
                    }
                }

                shelf_quads.push((i, self.project_quad_2d(&front_q, view_w, view_h)));
            }
        }

        faces_list.sort_by(|a, b| a.0.partial_cmp(&b.0).unwrap_or(std::cmp::Ordering::Equal));
        let mut faces_lit = String::with_capacity(512);
        let mut faces_mid = String::with_capacity(512);
        let mut faces_dim = String::with_capacity(512);
        for (_, tier, q) in &faces_list {
            let dst = match *tier {
                3 => &mut faces_deck,
                2 => &mut faces_lit,
                1 => &mut faces_mid,
                _ => &mut faces_dim,
            };
            let _ = write!(
                dst,
                "M {:.1} {:.1} L {:.1} {:.1} L {:.1} {:.1} L {:.1} {:.1} Z ",
                q[0].0, q[0].1, q[1].0, q[1].1, q[2].0, q[2].1, q[3].0, q[3].1
            );
        }

        CrtProjectedLayers {
            grid_inner,
            grid_outer,
            axis_x: String::new(),
            axis_y: String::new(),
            axis_z: String::new(),
            back_edges,
            faces_lit,
            faces_mid,
            faces_dim,
            faces_deck,
            faces_shoebox: String::new(),
            faces_shoebox_recess: String::new(),
            cabinet_edges: cab,
            specular_edges: spec,
            screen_backing: String::new(),
            screen_grid: String::new(),
            screen_frame: String::new(),
            controls_edges: ctrl,
            knob_caps: String::new(),
            knob_notches: String::new(),
            engravings,
            accent_edges: accent,
            phosphor_trace: String::new(),
            flip_discs: String::new(),
            screen_text: String::new(),
            screen_fx: String::new(),
            screen_err: String::new(),
            btn_ripples: String::new(),
            led_pwr: String::new(),
            led_sig: String::new(),
            led_dcd: String::new(),
            led_pwr_glow: String::new(),
            led_sig_glow: String::new(),
            led_dcd_glow: String::new(),
            crack_edges: String::new(),
            bandaid_fill: String::new(),
            bandaid_edges: String::new(),
            hand_fill: String::new(),
            hand_detail: String::new(),
            hand_wire: String::new(),
            hatch_lines,
            shelf_grey_fill: tape_buckets.grey_fill,
            shelf_grey_accent: tape_buckets.grey_accent,
            shelf_yellow_fill: tape_buckets.yellow_fill,
            shelf_yellow_accent: tape_buckets.yellow_accent,
            shelf_blue_fill: tape_buckets.blue_fill,
            shelf_blue_accent: tape_buckets.blue_accent,
            shelf_red_fill: tape_buckets.red_fill,
            shelf_red_accent: tape_buckets.red_accent,
            shelf_shade_light: tape_buckets.shade_light,
            shelf_shade_dark: tape_buckets.shade_dark,
            shelf_user_text: tape_buckets.user_text,
            shelf_cal_fill: tape_buckets.cal_fill,
            shelf_cal_accent: tape_buckets.cal_accent,
            shelf_cal_text: tape_buckets.cal_text,
            shelf_sel_fill: tape_buckets.sel_fill,
            shelf_sel_accent: tape_buckets.sel_accent,
            shelf_sel_text: tape_buckets.sel_text,
            shelf_sel_tier,
            shelf_sel_shade,
            shelf_visible: true,
            phantom_tape_wire: String::new(),
            phantom_tape_detail: String::new(),
            joy_fill: String::new(),
            joy_wire: String::new(),
            joy_accent: String::new(),
            stage_opacity: self.stage_opacity(),
            snake_active: self.snake.active || self.snake_boot_active,
            snake_rebinding: false,
            screen_center: (0.5, 0.5),
            screen_size: (0.0, 0.0),
            screen_cos: 0.0,
            yaw_deg: self.yaw.to_degrees().abs(),
            video_overlay_vis: false,
            knob1_rect: (0.0, 0.0, 0.0, 0.0),
            knob2_rect: (0.0, 0.0, 0.0, 0.0),
            knob3_rect: (0.0, 0.0, 0.0, 0.0),
            knob4_rect: (0.0, 0.0, 0.0, 0.0),
            slot_rect: (0.0, 0.0, 0.0, 0.0),
            cd_slot_rect: (0.0, 0.0, 0.0, 0.0),
            pwr_rect: (0.0, 0.0, 0.0, 0.0),
            svc_rect: (0.0, 0.0, 0.0, 0.0),
            vbi_rect: (0.0, 0.0, 0.0, 0.0),
            deck_btn1_rect: (0.0, 0.0, 0.0, 0.0),
            deck_btn2_rect: (0.0, 0.0, 0.0, 0.0),
            deck_btn3_rect: (0.0, 0.0, 0.0, 0.0),
            disp_rect: (0.0, 0.0, 0.0, 0.0),
            slap_rect: (0.0, 0.0, 0.0, 0.0),
            front_btn_quads: Vec::new(),
            shelf_quads,
            pwr_pulse: 0.0,
            sync_tear: 0.0,
            screen_fade: 1.0,
            bsod_active: false,
            power_on: self.power_on,
            side_view: false,
            view_mode: self.view_mode,
            right_vis: false,
            front_vis: false,
            right_panel_vis: false,
            deck_top_vis: false,
            deck_front_vis: false,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn appearance_settings_and_reduced_motion_behavior() {
        let mut st = Crt3dState::new();
        st.env_shake_t = 0.2;
        st.sync_tear = 0.7;
        st.apply_appearance_settings(false, true, true, true);
        assert!(!st.crt_scanlines_glow);
        assert!(st.reduced_motion);
        assert!(st.performance_mode);
        assert!(st.always_bluescreen);
        assert_eq!(st.stage_fade_t, 1.0);
        assert_eq!(st.env_shake_t, 1.0);
        assert_eq!(st.sync_tear, 0.0);

        let proj_no_glow = st.project_svg(720.0, 460.0);
        assert!(proj_no_glow.phosphor_trace.is_empty());
        assert!(proj_no_glow.led_pwr_glow.is_empty());
        assert!(proj_no_glow.led_sig_glow.is_empty());
        assert!(proj_no_glow.led_dcd_glow.is_empty());

        let phase_before = st.phosphor_phase;
        st.step_view(1);
        st.step(0.016);
        assert!(!st.side_anim_active);
        assert!((st.yaw - Crt3dState::SIDE_YAW).abs() < 1e-4);
        assert_eq!(st.phosphor_phase, phase_before);

        st.apply_appearance_settings(true, false, false, false);
        st.step_view(-1);
        for _ in 0..60 {
            st.step(0.016);
        }
        let proj_glow = st.project_svg(720.0, 460.0);
        assert!(!proj_glow.phosphor_trace.is_empty());
        assert!(!proj_glow.led_pwr_glow.is_empty());
    }

    #[test]
    fn shelf_bounds_and_out_of_range_selection_never_panic() {
        let mut st = Crt3dState::new();
        st.toggle_rear_shelf();
        st.shelf_labels.clear();
        st.shelf_visuals.clear();
        st.shelf_page = 999;
        st.shelf_selected = Some(42);
        for _ in 0..60 {
            st.step(0.016);
        }
        let proj = st.project_svg(720.0, 460.0);
        assert!(proj.shelf_visible);
        assert!(proj.shelf_sel_fill.is_empty());

        st.reconcile_shelf_selection(3, 1);
        assert_eq!(st.shelf_page, 0);
        assert_eq!(st.shelf_slides.len(), 3);
        assert_eq!(st.shelf_selected, None);
    }
}
