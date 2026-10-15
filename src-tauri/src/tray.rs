//! 托盘图标（进度环）与托盘菜单

use crate::schedule::{kind_name, QUICK_CUPS, SIP_ML};
use image::ImageBuffer;
use image::Rgba;
use std::f64::consts::PI;
use tauri::image::Image as TauriImage;
use tauri::menu::{
    CheckMenuItemBuilder, Menu, MenuBuilder, MenuItemBuilder, PredefinedMenuItem, SubmenuBuilder,
};
use tauri::{AppHandle, Wry};

/// 画 64x64 托盘图标：深色圆底 + 进度环 + 中央水滴色块
pub fn draw_tray_icon(pct: i64) -> Vec<u8> {
    let size = 64u32;
    let mut img: ImageBuffer<Rgba<u8>, Vec<u8>> = ImageBuffer::new(size, size);
    let cx = 32.0f64;
    let cy = 32.0f64;
    let r_out = 29.0f64;
    let ring_w = 7.0f64;
    let p = (pct.max(0).min(100)) as f64 / 100.0;

    let ring_col: (u8, u8, u8) = if pct >= 100 {
        (63, 185, 80)
    } else if pct >= 75 {
        (88, 166, 255)
    } else if pct >= 50 {
        (240, 136, 62)
    } else if pct >= 25 {
        (248, 81, 73)
    } else {
        (139, 148, 158)
    };

    for y in 0..size {
        for x in 0..size {
            let dx = x as f64 - cx + 0.5;
            let dy = y as f64 - cy + 0.5;
            let dist = (dx * dx + dy * dy).sqrt();
            let px = img.get_pixel_mut(x, y);
            if dist <= r_out {
                *px = Rgba([22, 27, 34, 255]);
                if dist >= r_out - ring_w {
                    let mut ang = dy.atan2(dx) + PI / 2.0; // 0 = 顶部，顺时针
                    if ang < 0.0 {
                        ang += 2.0 * PI;
                    }
                    if ang <= p * 2.0 * PI {
                        *px = Rgba([ring_col.0, ring_col.1, ring_col.2, 255]);
                    } else {
                        *px = Rgba([48, 54, 61, 255]);
                    }
                } else if dist <= 13.0 {
                    *px = Rgba([88, 166, 255, 255]);
                }
            } else {
                *px = Rgba([0, 0, 0, 0]);
            }
        }
    }
    let mut buf = Vec::new();
    let enc = image::codecs::png::PngEncoder::new(&mut buf);
    use image::ImageEncoder;
    enc.write_image(&img, size, size, image::ExtendedColorType::Rgba8)
        .expect("png encode");
    buf
}

pub fn tray_image(pct: i64) -> TauriImage<'static> {
    let bytes = draw_tray_icon(pct);
    TauriImage::from_bytes(&bytes).expect("tray icon")
}

pub struct MenuData {
    pub progress_text: String,
    pub next_text: String,
    pub cup: i64,
    pub half: i64,
    pub freq: Vec<i64>,
    pub undo_text: Option<String>,
    pub paused: bool,
    pub day_off: bool,
    pub bonus_on: bool,
    pub bonus_ml: i64,
    pub anim_level: String,
    pub tom_remind: bool,
    pub float_on: bool,
    pub autostart_on: bool,
}

fn item(app: &AppHandle, id: &str, text: &str) -> tauri::menu::MenuItem<Wry> {
    MenuItemBuilder::with_id(id, text).build(app).unwrap()
}
fn check(app: &AppHandle, id: &str, text: &str, checked: bool) -> tauri::menu::CheckMenuItem<Wry> {
    CheckMenuItemBuilder::with_id(id, text)
        .checked(checked)
        .build(app)
        .unwrap()
}

pub fn build_menu(app: &AppHandle, d: &MenuData) -> Menu<Wry> {
    let progress = MenuItemBuilder::with_id("m_progress", &d.progress_text)
        .enabled(false)
        .build(app)
        .unwrap();
    let next = MenuItemBuilder::with_id("m_next", &d.next_text)
        .enabled(false)
        .build(app)
        .unwrap();

    let mut other = SubmenuBuilder::new(app, "其他水量 / 饮品");
    for (i, amt) in d.freq.iter().enumerate() {
        other =
            other.item(&item(app, &format!("drink_freq_{}", i), &format!("喝 {} ml（常用）", amt)));
    }
    for amt in QUICK_CUPS {
        other = other.item(&item(app, &format!("drink_q_{}", amt), &format!("喝 {} ml", amt)));
    }
    other = other.item(&item(app, "drink_custom", "自定义水量…"));
    other = other.item(&PredefinedMenuItem::separator(app).unwrap());
    for k in ["tea", "coffee", "milk"] {
        other = other.item(&item(
            app,
            &format!("drink_kind_{}", k),
            &format!("喝了一杯{}（{} ml）", kind_name(k), d.cup),
        ));
    }

    let mut anim = SubmenuBuilder::new(app, "Tom 动画");
    for (k, name) in [("quiet", "安静"), ("normal", "正常"), ("lively", "活泼")] {
        anim = anim.item(&check(app, &format!("anim_{}", k), name, d.anim_level == k));
    }

    let mut more = SubmenuBuilder::new(app, "更多");
    more = more.item(&item(app, "settings", "设置…"));
    more = more.item(&item(app, "month", "本月日历"));
    more = more.item(&item(app, "export", "导出全部记录（CSV）"));
    more = more.item(&check(
        app,
        "bonus",
        &format!("今天运动 / 很热：目标 +{} ml", d.bonus_ml),
        d.bonus_on,
    ));
    more = more.item(&PredefinedMenuItem::separator(app).unwrap());
    more = more.item(&anim.build().unwrap());
    more = more.item(&check(
        app,
        "tom_remind",
        "让 Tom 先提醒（3 分钟没喝再弹通知）",
        d.tom_remind,
    ));
    more = more.item(&check(app, "float", "桌面悬浮窗（Tom）", d.float_on));
    more = more.item(&check(app, "autostart", "开机自动启动", d.autostart_on));
    more = more.item(&item(app, "trayhelp", "托盘图标找不到？"));
    more = more.item(&item(app, "reset", "重置今日数据…"));

    MenuBuilder::new(app)
        .item(&progress)
        .item(&next)
        .separator()
        .item(&item(app, "drink_cup", &format!("喝了一杯（{} ml）", d.cup)))
        .item(&item(app, "drink_half", &format!("喝了半杯（{} ml）", d.half)))
        .item(&item(app, "drink_sip", &format!("喝了几口（{} ml）", SIP_ML)))
        .item(&other.build().unwrap())
        .item(&item(
            app,
            "undo",
            d.undo_text.as_deref().unwrap_or("撤销上次（暂无记录）"),
        ))
        .separator()
        .item(&item(app, "chart", "查看今日记录（曲线）"))
        .item(&check(app, "pause", if d.paused { "继续提醒" } else { "暂停提醒" }, d.paused))
        .item(&check(app, "dayoff", "今天休息（不提醒）", d.day_off))
        .item(&more.build().unwrap())
        .separator()
        .item(&item(app, "quit", "退出"))
        .build()
        .unwrap()
}
