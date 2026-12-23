use slint::{Image, Rgb8Pixel, SharedPixelBuffer};
use std::f32::consts::PI;

pub struct TestFrameResult {
    pub image: Image,
    pub label: String,
}

#[derive(Clone, Copy)]
struct Rgb(u8, u8, u8);

impl Rgb {
    #[inline]
    fn to_pixel(self) -> Rgb8Pixel {
        Rgb8Pixel {
            r: self.0,
            g: self.1,
            b: self.2,
        }
    }
}

struct Canvas {
    w: usize,
    h: usize,
    pixels: Vec<Rgb8Pixel>,
}

impl Canvas {
    fn new(w: usize, h: usize, bg: Rgb) -> Self {
        Self {
            w,
            h,
            pixels: vec![bg.to_pixel(); w * h],
        }
    }

    #[inline]
    fn set(&mut self, x: i32, y: i32, c: Rgb) {
        if x >= 0 && y >= 0 && (x as usize) < self.w && (y as usize) < self.h {
            self.pixels[(y as usize) * self.w + (x as usize)] = c.to_pixel();
        }
    }

    fn fill_rect(&mut self, x: i32, y: i32, rw: i32, rh: i32, c: Rgb) {
        if rw <= 0 || rh <= 0 {
            return;
        }
        let x0 = x.max(0).min(self.w as i32);
        let y0 = y.max(0).min(self.h as i32);
        let x1 = (x + rw).max(0).min(self.w as i32);
        let y1 = (y + rh).max(0).min(self.h as i32);
        let px = c.to_pixel();
        for py in y0..y1 {
            let row = (py as usize) * self.w;
            for qx in x0..x1 {
                self.pixels[row + (qx as usize)] = px;
            }
        }
    }

    fn draw_rect_outline(&mut self, x: i32, y: i32, rw: i32, rh: i32, thickness: i32, c: Rgb) {
        if rw <= 0 || rh <= 0 || thickness <= 0 {
            return;
        }
        let t = thickness.min(rw / 2).min(rh / 2).max(1);
        self.fill_rect(x, y, rw, t, c);
        self.fill_rect(x, y + rh - t, rw, t, c);
        self.fill_rect(x, y, t, rh, c);
        self.fill_rect(x + rw - t, y, t, rh, c);
    }

    fn draw_line(&mut self, x0: i32, y0: i32, x1: i32, y1: i32, c: Rgb) {
        let mut x = x0;
        let mut y = y0;
        let dx = (x1 - x0).abs();
        let sx = if x0 < x1 { 1 } else { -1 };
        let dy = -(y1 - y0).abs();
        let sy = if y0 < y1 { 1 } else { -1 };
        let mut err = dx + dy;
        loop {
            self.set(x, y, c);
            if x == x1 && y == y1 {
                break;
            }
            let e2 = 2 * err;
            if e2 >= dy {
                err += dy;
                x += sx;
            }
            if e2 <= dx {
                err += dx;
                y += sy;
            }
        }
    }

    fn draw_circle(&mut self, cx: i32, cy: i32, radius: i32, c: Rgb) {
        if radius <= 0 {
            return;
        }
        let steps = (radius * 7).max(48) as usize;
        let mut px_prev = cx + radius;
        let mut py_prev = cy;
        for i in 1..=steps {
            let a = (i as f32 / steps as f32) * 2.0 * PI;
            let px = cx + (a.cos() * radius as f32).round() as i32;
            let py = cy + (a.sin() * radius as f32).round() as i32;
            self.draw_line(px_prev, py_prev, px, py, c);
            px_prev = px;
            py_prev = py;
        }
    }

    fn draw_text(&mut self, x: i32, y: i32, scale: i32, c: Rgb, txt: &str) {
        let s = scale.max(1);
        let mut cx = x;
        for ch in txt.chars() {
            let glyph = glyph_5x7(ch.to_ascii_uppercase());
            for (row_idx, &bits) in glyph.iter().enumerate() {
                for col_idx in 0..5 {
                    if (bits >> (4 - col_idx)) & 1 == 1 {
                        self.fill_rect(cx + col_idx * s, y + (row_idx as i32) * s, s, s, c);
                    }
                }
            }
            cx += 6 * s;
        }
    }

    fn into_image(self) -> Image {
        let mut buf = SharedPixelBuffer::<Rgb8Pixel>::new(self.w as u32, self.h as u32);
        buf.make_mut_slice().copy_from_slice(&self.pixels);
        Image::from_rgb8(buf)
    }
}

fn glyph_5x7(c: char) -> [u8; 7] {
    match c {
        'A' => [0x0E, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11],
        'B' => [0x1E, 0x11, 0x11, 0x1E, 0x11, 0x11, 0x1E],
        'C' => [0x0E, 0x11, 0x10, 0x10, 0x10, 0x11, 0x0E],
        'D' => [0x1E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x1E],
        'E' => [0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x1F],
        'F' => [0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x10],
        'G' => [0x0E, 0x11, 0x10, 0x17, 0x11, 0x11, 0x0F],
        'H' => [0x11, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11],
        'I' => [0x0E, 0x04, 0x04, 0x04, 0x04, 0x04, 0x0E],
        'J' => [0x07, 0x02, 0x02, 0x02, 0x02, 0x12, 0x0C],
        'K' => [0x11, 0x12, 0x14, 0x18, 0x14, 0x12, 0x11],
        'L' => [0x10, 0x10, 0x10, 0x10, 0x10, 0x10, 0x1F],
        'M' => [0x11, 0x1B, 0x15, 0x15, 0x11, 0x11, 0x11],
        'N' => [0x11, 0x19, 0x15, 0x13, 0x11, 0x11, 0x11],
        'O' => [0x0E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E],
        'P' => [0x1E, 0x11, 0x11, 0x1E, 0x10, 0x10, 0x10],
        'Q' => [0x0E, 0x11, 0x11, 0x11, 0x15, 0x12, 0x0D],
        'R' => [0x1E, 0x11, 0x11, 0x1E, 0x14, 0x12, 0x11],
        'S' => [0x0E, 0x11, 0x10, 0x0E, 0x01, 0x11, 0x0E],
        'T' => [0x1F, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04],
        'U' => [0x11, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E],
        'V' => [0x11, 0x11, 0x11, 0x11, 0x11, 0x0A, 0x04],
        'W' => [0x11, 0x11, 0x11, 0x15, 0x15, 0x1B, 0x11],
        'X' => [0x11, 0x11, 0x0A, 0x04, 0x0A, 0x11, 0x11],
        'Y' => [0x11, 0x11, 0x0A, 0x04, 0x04, 0x04, 0x04],
        'Z' => [0x1F, 0x01, 0x02, 0x04, 0x08, 0x10, 0x1F],
        '0' => [0x0E, 0x11, 0x13, 0x15, 0x19, 0x11, 0x0E],
        '1' => [0x04, 0x0C, 0x04, 0x04, 0x04, 0x04, 0x0E],
        '2' => [0x0E, 0x11, 0x01, 0x06, 0x08, 0x10, 0x1F],
        '3' => [0x1E, 0x01, 0x01, 0x0E, 0x01, 0x01, 0x1E],
        '4' => [0x02, 0x06, 0x0A, 0x12, 0x1F, 0x02, 0x02],
        '5' => [0x1F, 0x10, 0x1E, 0x01, 0x01, 0x11, 0x0E],
        '6' => [0x0E, 0x10, 0x10, 0x1E, 0x11, 0x11, 0x0E],
        '7' => [0x1F, 0x01, 0x02, 0x04, 0x08, 0x08, 0x08],
        '8' => [0x0E, 0x11, 0x11, 0x0E, 0x11, 0x11, 0x0E],
        '9' => [0x0E, 0x11, 0x11, 0x0F, 0x01, 0x01, 0x0E],
        ':' => [0x00, 0x04, 0x04, 0x00, 0x04, 0x04, 0x00],
        '/' => [0x01, 0x02, 0x02, 0x04, 0x08, 0x08, 0x10],
        '.' => [0x00, 0x00, 0x00, 0x00, 0x00, 0x04, 0x04],
        '-' => [0x00, 0x00, 0x00, 0x1F, 0x00, 0x00, 0x00],
        '+' => [0x00, 0x04, 0x04, 0x1F, 0x04, 0x04, 0x00],
        '(' => [0x02, 0x04, 0x08, 0x08, 0x08, 0x04, 0x02],
        ')' => [0x08, 0x04, 0x02, 0x02, 0x02, 0x04, 0x08],
        _ => [0x00; 7],
    }
}

#[allow(dead_code)]
pub fn render_test_frame(mode: i32, elapsed_sec: f32, frame_idx: u64) -> Option<TestFrameResult> {
    render_test_frame_with_fx(mode, elapsed_sec, frame_idx, true)
}

pub fn render_test_frame_with_fx(
    mode: i32,
    elapsed_sec: f32,
    frame_idx: u64,
    scanlines: bool,
) -> Option<TestFrameResult> {
    match mode {
        1 => Some(render_calibration_sweeper(elapsed_sec)),
        2 => Some(render_smpte_bars(elapsed_sec, frame_idx)),
        3 => Some(render_carrier_motion(elapsed_sec, scanlines)),
        _ => None,
    }
}

fn render_calibration_sweeper(elapsed_sec: f32) -> TestFrameResult {
    const MODES: [(usize, usize, &str); 6] = [
        (160, 120, "160X120 4:3"),
        (240, 180, "240X180 4:3"),
        (320, 240, "320X240 4:3"),
        (320, 180, "320X180 16:9"),
        (128, 96, "128X96 4:3"),
        (160, 144, "160X144 10:9"),
    ];
    let cycle_sec = 2.4_f32;
    let total_t = (elapsed_sec / cycle_sec).max(0.0);
    let idx = (total_t.floor() as usize) % MODES.len();
    let frac = total_t.fract();
    let (w, h, res_lbl) = MODES[idx];

    let mut c = Canvas::new(w, h, Rgb(9, 12, 18));

    // Fine background grid
    let step = (w / 10).max(12) as i32;
    for gx in (step..(w as i32)).step_by(step as usize) {
        c.draw_line(gx, 2, gx, h as i32 - 3, Rgb(22, 34, 50));
    }
    for gy in (step..(h as i32)).step_by(step as usize) {
        c.draw_line(2, gy, w as i32 - 3, gy, Rgb(22, 34, 50));
    }

    // Outer double calibration frame: white edge + cyan inner edge
    c.draw_rect_outline(0, 0, w as i32, h as i32, 1, Rgb(235, 245, 255));
    c.draw_rect_outline(1, 1, w as i32 - 2, h as i32 - 2, 1, Rgb(91, 192, 235));

    // Corner L-brackets & 45-deg diagonal ticks to reveal any edge clipping
    let arm = (w.min(h) / 7).max(10) as i32;
    let tick = (arm / 2).max(5);
    let crimson = Rgb(218, 44, 78);
    let wi = w as i32;
    let hi = h as i32;
    // Top-left
    c.fill_rect(3, 3, arm, 2, crimson);
    c.fill_rect(3, 3, 2, arm, crimson);
    c.draw_line(2, 2, 2 + tick, 2 + tick, Rgb(250, 204, 21));
    // Top-right
    c.fill_rect(wi - 3 - arm, 3, arm, 2, crimson);
    c.fill_rect(wi - 5, 3, 2, arm, crimson);
    c.draw_line(wi - 3, 2, wi - 3 - tick, 2 + tick, Rgb(250, 204, 21));
    // Bottom-left
    c.fill_rect(3, hi - 5, arm, 2, crimson);
    c.fill_rect(3, hi - 3 - arm, 2, arm, crimson);
    c.draw_line(2, hi - 3, 2 + tick, hi - 3 - tick, Rgb(250, 204, 21));
    // Bottom-right
    c.fill_rect(wi - 3 - arm, hi - 5, arm, 2, crimson);
    c.fill_rect(wi - 5, hi - 3 - arm, 2, arm, crimson);
    c.draw_line(wi - 3, hi - 3, wi - 3 - tick, hi - 3 - tick, Rgb(250, 204, 21));

    // Center crosshair & true circle (r = min(w, h) * 0.30) for stretch check
    let cx = wi / 2;
    let cy = hi / 2;
    let rad = ((w.min(h) as f32) * 0.30).round() as i32;
    c.draw_circle(cx, cy, rad, Rgb(91, 192, 235));
    c.draw_line(cx - 12, cy, cx + 12, cy, Rgb(248, 250, 252));
    c.draw_line(cx, cy - 12, cx, cy + 12, Rgb(248, 250, 252));

    // Top-left baked badge
    let scale = if w >= 240 { 2 } else { 1 };
    c.fill_rect(6, 6, (res_lbl.len() as i32 * 6 * scale) + 8, 7 * scale + 6, Rgb(6, 8, 12));
    c.draw_rect_outline(6, 6, (res_lbl.len() as i32 * 6 * scale) + 8, 7 * scale + 6, 1, Rgb(91, 192, 235));
    c.draw_text(10, 9, scale, Rgb(240, 248, 255), res_lbl);

    let sub = "TEST 1 CAL";
    let sub_w = sub.len() as i32 * 6;
    c.fill_rect(cx - sub_w / 2 - 4, cy + rad + 4, sub_w + 8, 11, Rgb(6, 8, 12));
    c.draw_text(cx - sub_w / 2, cy + rad + 6, 1, Rgb(148, 163, 184), sub);

    // Cycle progress bar near bottom
    let bar_w = (wi - 24).max(20);
    let fill_w = ((bar_w as f32) * frac).round() as i32;
    c.fill_rect(12, hi - 10, bar_w, 3, Rgb(24, 32, 46));
    c.fill_rect(12, hi - 10, fill_w, 3, Rgb(91, 192, 235));

    TestFrameResult {
        image: c.into_image(),
        label: format!("TEST 1: {}", res_lbl),
    }
}

fn render_smpte_bars(elapsed_sec: f32, frame_idx: u64) -> TestFrameResult {
    let w = 320_usize;
    let h = 240_usize;
    let mut c = Canvas::new(w, h, Rgb(10, 10, 12));

    let bars = [
        Rgb(192, 192, 192), // 75% White
        Rgb(192, 192, 0),   // Yellow
        Rgb(0, 192, 192),   // Cyan
        Rgb(0, 192, 0),     // Green
        Rgb(192, 0, 192),   // Magenta
        Rgb(192, 0, 0),     // Red
        Rgb(0, 0, 192),     // Blue
    ];
    let castellations = [
        Rgb(0, 0, 192),
        Rgb(16, 16, 16),
        Rgb(192, 0, 192),
        Rgb(16, 16, 16),
        Rgb(0, 192, 192),
        Rgb(16, 16, 16),
        Rgb(192, 192, 192),
    ];

    let h_top = 162_i32;
    let h_mid = 24_i32;
    let h_bot = h as i32 - h_top - h_mid;
    for i in 0..7 {
        let x0 = (i * w / 7) as i32;
        let x1 = ((i + 1) * w / 7) as i32;
        c.fill_rect(x0, 0, x1 - x0, h_top, bars[i]);
        c.fill_rect(x0, h_top, x1 - x0, h_mid, castellations[i]);
    }

    // Smooth grayscale phosphor ramp + pluge strip at bottom
    let ramp_y = h_top + h_mid;
    let ramp_h = h_bot / 2;
    for x in 0..w {
        let g = ((x as f32 / (w - 1) as f32) * 255.0).round() as u8;
        c.fill_rect(x as i32, ramp_y, 1, ramp_h, Rgb(g, g, g));
    }
    let pluge_y = ramp_y + ramp_h;
    let pluge_h = h as i32 - pluge_y;
    c.fill_rect(0, pluge_y, 58, pluge_h, Rgb(0, 32, 76));
    c.fill_rect(58, pluge_y, 58, pluge_h, Rgb(235, 235, 235));
    c.fill_rect(116, pluge_y, 58, pluge_h, Rgb(56, 0, 108));
    c.fill_rect(174, pluge_y, 48, pluge_h, Rgb(16, 16, 16));
    c.fill_rect(222, pluge_y, 18, pluge_h, Rgb(6, 6, 6));
    c.fill_rect(240, pluge_y, 18, pluge_h, Rgb(16, 16, 16));
    c.fill_rect(258, pluge_y, 18, pluge_h, Rgb(28, 28, 28));
    c.fill_rect(276, pluge_y, 44, pluge_h, Rgb(16, 16, 16));

    // Moving horizontal phosphor scan-bar (smooth top-to-bottom sweep)
    let scan_y = ((elapsed_sec * 95.0) as i32) % (h as i32);
    c.fill_rect(0, scan_y, w as i32, 2, Rgb(255, 255, 255));
    c.fill_rect(0, scan_y + 2, w as i32, 1, Rgb(91, 192, 235));

    let badge = format!("SMPTE F:{:04} 30FPS", frame_idx % 10000);
    c.fill_rect(10, 10, badge.len() as i32 * 6 + 8, 13, Rgb(10, 12, 18));
    c.draw_rect_outline(10, 10, badge.len() as i32 * 6 + 8, 13, 1, Rgb(91, 192, 235));
    c.draw_text(14, 13, 1, Rgb(240, 248, 255), &badge);

    TestFrameResult {
        image: c.into_image(),
        label: "TEST 2: SMPTE 320X240".to_string(),
    }
}

fn render_carrier_motion(elapsed_sec: f32, scanlines: bool) -> TestFrameResult {
    let w = 320_usize;
    let h = 240_usize;
    let mut c = Canvas::new(w, h, Rgb(7, 10, 16));

    // Scrolling retro carrier grid
    let scroll_x = (elapsed_sec * 36.0) as i32 % 24;
    let scroll_y = (elapsed_sec * 18.0) as i32 % 24;
    for x in (0..w as i32 + 24).step_by(24) {
        c.draw_line(x - scroll_x, 0, x - scroll_x, h as i32 - 36, Rgb(18, 32, 48));
    }
    for y in (0..h as i32 - 36).step_by(24) {
        let yy = (y + scroll_y) % (h as i32 - 36);
        c.draw_line(0, yy, w as i32 - 1, yy, Rgb(18, 32, 48));
    }

    // Subtle CRT phosphor scanlines (respects Appearance & Accessibility toggle)
    if scanlines {
        for y in (1..h as i32).step_by(3) {
            c.draw_line(0, y, w as i32 - 1, y, Rgb(5, 7, 11));
        }
    }

    // Bouncing / Lissajous luminous carrier target + trails
    for trail in (0..=4).rev() {
        let t = (elapsed_sec - trail as f32 * 0.055).max(0.0);
        let tx = 160 + ((t * 1.45).sin() * 98.0).round() as i32;
        let ty = 98 + ((t * 2.15).cos() * 52.0).round() as i32;
        if trail == 0 {
            c.draw_circle(tx, ty, 24, Rgb(91, 192, 235));
            c.draw_circle(tx, ty, 15, Rgb(218, 44, 78));
            c.draw_line(tx, ty - 10, tx + 10, ty, Rgb(240, 248, 255));
            c.draw_line(tx + 10, ty, tx, ty + 10, Rgb(240, 248, 255));
            c.draw_line(tx, ty + 10, tx - 10, ty, Rgb(240, 248, 255));
            c.draw_line(tx - 10, ty, tx, ty - 10, Rgb(240, 248, 255));
        } else {
            let fade = (5 - trail) * 28;
            c.draw_circle(tx, ty, 22 - trail * 2, Rgb(20, fade as u8, (fade + 40) as u8));
        }
    }

    // Live carrier waveform strip along bottom
    c.fill_rect(0, h as i32 - 34, w as i32, 34, Rgb(8, 12, 20));
    c.draw_line(0, h as i32 - 34, w as i32 - 1, h as i32 - 34, Rgb(59, 130, 246));
    let mut prev_y = h as i32 - 17;
    for x in 0..w as i32 {
        let xf = x as f32 * 0.09 + elapsed_sec * 9.0;
        let amp = (xf.sin() * 0.65 + (xf * 2.3 - elapsed_sec * 4.0).cos() * 0.35) * 10.0;
        let py = (h as i32 - 17) + amp.round() as i32;
        if x > 0 {
            c.draw_line(x - 1, prev_y, x, py, Rgb(91, 192, 235));
        }
        prev_y = py;
    }

    // Rolling timecode & header
    let tot_frames = (elapsed_sec * 30.0).round() as u32;
    let ff = tot_frames % 30;
    let ss = (tot_frames / 30) % 60;
    let mm = (tot_frames / 1800) % 60;
    let hdr = format!("NBSC+ CARRIER {:02}:{:02}:{:02}", mm, ss, ff);
    c.fill_rect(8, 8, hdr.len() as i32 * 6 + 8, 13, Rgb(6, 9, 15));
    c.draw_rect_outline(8, 8, hdr.len() as i32 * 6 + 8, 13, 1, Rgb(218, 44, 78));
    c.draw_text(12, 11, 1, Rgb(240, 248, 255), &hdr);

    TestFrameResult {
        image: c.into_image(),
        label: "TEST 3: CARRIER 320X240".to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_modes_bounds_and_scanlines_toggle() {
        assert!(render_test_frame_with_fx(0, 0.0, 0, true).is_none());
        assert!(render_test_frame_with_fx(-1, 0.0, 0, true).is_none());
        assert!(render_test_frame_with_fx(4, 0.0, 0, true).is_none());

        for mode in 1..=3 {
            let res = render_test_frame_with_fx(mode, 1.0, 5, true);
            assert!(res.is_some());
        }
        assert!(render_test_frame(1, 0.5, 1).is_some());

        let with_scan = render_carrier_motion(0.5, true).image;
        let without_scan = render_carrier_motion(0.5, false).image;
        assert_eq!(with_scan.size(), without_scan.size());
        assert_ne!(with_scan.to_rgb8().unwrap().as_bytes(), without_scan.to_rgb8().unwrap().as_bytes());
    }
}
