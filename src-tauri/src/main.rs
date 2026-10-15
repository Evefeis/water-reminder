#![cfg_attr(windows, windows_subsystem = "windows")]
//! 喝水提醒 · Tauri 2 后端
//! 功能：托盘常驻、动态提醒调度、悬浮 Tom、曲线/月历/设置窗口、全局快捷键、开机自启

mod data;
mod schedule;
mod sound;
mod tray;
mod winapi;

use chrono::{Datelike, Duration, Local, NaiveDate, NaiveDateTime};
use data::{AppConfig, DayData, LogEntry, Settings, DATA_LOCK};
use rand::seq::SliceRandom;
use serde::Serialize;
use std::collections::HashMap;
use std::sync::{atomic::AtomicBool, Mutex, OnceLock};
use tauri::{AppHandle, Emitter, Manager};

static APP: OnceLock<AppHandle> = OnceLock::new();
fn app_handle() -> &'static AppHandle {
    APP.get().expect("app not initialized")
}

struct TomPending {
    at: std::time::Instant,
    drunk: i64,
    held: Option<String>,
    stage: u8, // 0 轻提示已发，1 中提示已发
}

struct AppState {
    cfg: Mutex<AppConfig>,
    data: Mutex<DayData>,
    held: Mutex<Option<String>>,
    tom_pending: Mutex<Option<TomPending>>,
    escalating: AtomicBool,
    stop: AtomicBool,
    day_cache: Mutex<HashMap<String, DayCache>>,
}

#[derive(Default)]
struct DayCache {
    streak_prev: Option<i64>,
    freq: Option<Vec<i64>>,
}

impl AppState {
    fn new() -> Self {
        let cfg = data::load_config();
        let d = data::load_data(&cfg.settings);
        AppState {
            cfg: Mutex::new(cfg),
            data: Mutex::new(d),
            held: Mutex::new(None),
            tom_pending: Mutex::new(None),
            escalating: AtomicBool::new(false),
            stop: AtomicBool::new(false),
            day_cache: Mutex::new(HashMap::new()),
        }
    }
}

fn state() -> &'static AppState {
    static S: OnceLock<AppState> = OnceLock::new();
    S.get_or_init(AppState::new)
}

// ---------- DTO ----------

#[derive(Serialize, Clone)]
struct StateDto {
    drunk: i64,
    total: i64,
    pct: i64,
    stage: String,
    paused: bool,
    day_off: bool,
    bonus: i64,
    next_text: String,
    streak: i64,
    goal_ml: i64,
    cup_ml: i64,
    half_ml: i64,
    sip_ml: i64,
    suggest: i64,
    float_enabled: bool,
    anim_level: String,
    tom_remind: bool,
    sound_enabled: bool,
    is_lunch: bool,
    date: String,
}

fn streak_of(st: &AppState, d: &DayData, cfg: &AppConfig) -> i64 {
    let mut cache = st.day_cache.lock().unwrap();
    let entry = cache.entry(d.date.clone()).or_default();
    let prev = *entry.streak_prev.get_or_insert_with(|| data::streak_before_today(&cfg.settings));
    prev + if d.drunk >= d.total.max(1) { 1 } else { 0 }
}

fn freq_amounts(st: &AppState, d: &DayData, cfg: &AppConfig) -> Vec<i64> {
    let excl = [cfg.settings.cup_ml, schedule::half_cup(&cfg.settings), schedule::SIP_ML];
    let mut cache = st.day_cache.lock().unwrap();
    let entry = cache.entry(d.date.clone()).or_default();
    entry
        .freq
        .get_or_insert_with(|| data::frequent_amounts(&excl, 14, 8))
        .clone()
}

fn build_state_dto() -> StateDto {
    let st = state();
    let cfg = st.cfg.lock().unwrap().clone();
    let d = st.data.lock().unwrap().clone();
    let now = Local::now().naive_local();
    let pct = (d.drunk * 100 / d.total.max(1)).min(100);
    StateDto {
        drunk: d.drunk,
        total: d.total,
        pct,
        stage: schedule::stage_of(&d).to_string(),
        paused: d.paused,
        day_off: d.day_off,
        bonus: d.bonus,
        next_text: schedule::next_remind_text(&cfg.settings, &d, now),
        streak: streak_of(st, &d, &cfg),
        goal_ml: cfg.settings.goal_ml,
        cup_ml: cfg.settings.cup_ml,
        half_ml: schedule::half_cup(&cfg.settings),
        sip_ml: schedule::SIP_ML,
        suggest: schedule::suggest_amount(&cfg.settings, &d, now),
        float_enabled: cfg.float_enabled,
        anim_level: cfg.anim_level.clone(),
        tom_remind: cfg.tom_remind,
        sound_enabled: cfg.settings.sound_enabled,
        is_lunch: schedule::is_lunch(&cfg.settings, now),
        date: d.date.clone(),
    }
}

fn emit_state() {
    let dto = build_state_dto();
    let _ = app_handle().emit("state-changed", &dto);
    refresh_tray();
}

// ---------- 托盘 ----------

fn tray_pct(d: &DayData) -> i64 {
    (d.drunk * 100 / d.total.max(1)).min(100)
}

fn refresh_tray() {
    let app = app_handle();
    let st = state();
    let cfg = st.cfg.lock().unwrap().clone();
    let d = st.data.lock().unwrap().clone();
    let now = Local::now().naive_local();
    let freq = freq_amounts(st, &d, &cfg);
    let undo_text = d.logs.last().map(|lg| {
        format!(
            "撤销上次（{} {}）",
            schedule::log_label(lg, cfg.settings.count_other_drinks),
            lg.time
        )
    });
    let pct = tray_pct(&d);
    let streak = streak_of(st, &d, &cfg);
    let tail = if streak >= 2 {
        format!("   连续 {} 天", streak)
    } else {
        String::new()
    };
    let md = tray::MenuData {
        progress_text: format!("今日  {} / {} ml   ({}%){}", d.drunk, d.total, pct, tail),
        next_text: schedule::next_remind_text(&cfg.settings, &d, now),
        cup: cfg.settings.cup_ml,
        half: schedule::half_cup(&cfg.settings),
        freq: freq.into_iter().take(3).collect(),
        undo_text,
        paused: d.paused,
        day_off: d.day_off,
        bonus_on: d.bonus > 0,
        bonus_ml: cfg.settings.bonus_ml,
        anim_level: cfg.anim_level.clone(),
        tom_remind: cfg.tom_remind,
        float_on: cfg.float_enabled,
        autostart_on: is_autostart(),
    };
    if let Some(t) = app.tray_by_id("main") {
        let _ = t.set_icon(Some(tray::tray_image(pct)));
        let _ = t.set_tooltip(Some(format!(
            "{}/{} ml ({}%)  v{}",
            d.drunk,
            d.total,
            pct,
            env!("CARGO_PKG_VERSION")
        )));
        let _ = t.set_menu(Some(tray::build_menu(app, &md)));
    }
}

fn is_autostart() -> bool {
    use tauri_plugin_autostart::ManagerExt;
    app_handle()
        .autolaunch()
        .is_enabled()
        .unwrap_or(false)
}

// ---------- 记录 ----------

#[derive(Serialize)]
struct RecordResult {
    drunk: i64,
    total: i64,
    reached: bool,
    streak: i64,
}

fn do_record(amount: i64, kind: &str) -> RecordResult {
    let st = state();
    let (cfg_snapshot, counted);
    {
        let cfg = st.cfg.lock().unwrap();
        counted = if kind == "water" || cfg.settings.count_other_drinks {
            amount.max(0)
        } else {
            0
        };
        cfg_snapshot = cfg.clone();
    }
    let (after, total, before, reached);
    {
        let _g = DATA_LOCK.lock().unwrap();
        let mut d = st.data.lock().unwrap();
        before = d.drunk;
        d.drunk = before + counted;
        d.logs.push(LogEntry {
            time: Local::now().format("%H:%M").to_string(),
            amount: counted,
            raw: amount.max(0),
            kind: kind.to_string(),
        });
        d.next_remind = None; // 按最新进度重排
        *st.held.lock().unwrap() = None;
        data::save_data(&d);
        after = d.drunk;
        total = d.total;
        reached = before < total && after >= total;
    }
    emit_state();
    // 悬浮窗播放喝水动画
    if cfg_snapshot.float_enabled {
        let _ = app_handle().emit(
            "drink-anim",
            serde_json::json!({ "amount": amount, "reached": reached }),
        );
    }
    let streak = {
        let d = st.data.lock().unwrap();
        streak_of(st, &d, &cfg_snapshot)
    };
    if reached {
        let tail = if streak >= 2 {
            format!("，已连续达标 {} 天", streak)
        } else {
            String::new()
        };
        notify("今日目标达成！", &format!("共喝了 {} ml{}", after, tail));
    }
    RecordResult { drunk: after, total, reached, streak }
}

fn do_undo() -> Option<String> {
    let st = state();
    let label;
    {
        let _g = DATA_LOCK.lock().unwrap();
        let mut d = st.data.lock().unwrap();
        let last = d.logs.pop()?;
        d.drunk = (d.drunk - last.amount).max(0);
        d.next_remind = None;
        data::save_data(&d);
        let cfg = st.cfg.lock().unwrap();
        label = format!(
            "撤销了 {} 的 {}",
            last.time,
            schedule::log_label(&last, cfg.settings.count_other_drinks)
        );
    }
    emit_state();
    Some(label)
}

fn do_snooze(minutes: i64) {
    let st = state();
    {
        let _g = DATA_LOCK.lock().unwrap();
        let mut d = st.data.lock().unwrap();
        let nt = Local::now().naive_local() + Duration::minutes(minutes);
        d.next_remind = Some(nt.format("%Y-%m-%dT%H:%M:%S").to_string());
        data::save_data(&d);
    }
    *st.tom_pending.lock().unwrap() = None;
    *st.held.lock().unwrap() = None;
    emit_state();
}

// ---------- 通知 / 提醒 ----------

fn notify(title: &str, body: &str) {
    use tauri_plugin_notification::NotificationExt;
    let r = app_handle()
        .notification()
        .builder()
        .title(title)
        .body(body)
        .show();
    if let Err(e) = r {
        data::log_error(&format!("notify failed: {}", e));
    }
}

/// 把 toast 提醒窗或悬浮窗放到右下角（任务栏上方）
fn place_bottom_right(label: &str) {
    let app = app_handle();
    if let Some(w) = app.get_webview_window(label) {
        if let Ok(Some(mon)) = w.primary_monitor().or_else(|_| app.primary_monitor()) {
            let ms = mon.size();
            let scale = mon.scale_factor();
            if let Ok(sz) = w.outer_size() {
                let x = (ms.width as i32 - sz.width as i32 - (16.0 * scale) as i32).max(0);
                let y = (ms.height as i32 - sz.height as i32 - (48.0 * scale) as i32).max(0);
                let _ = w.set_position(tauri::Position::Physical(tauri::PhysicalPosition { x, y }));
                return;
            }
        }
        // 兜底：相对主屏幕右下角
        if let (Ok(Some(mon)), Ok(sz)) = (app.primary_monitor(), w.outer_size()) {
            let ms = mon.size();
            let scale = mon.scale_factor();
            let x = (ms.width as i32 - sz.width as i32 - (16.0 * scale) as i32).max(0);
            let y = (ms.height as i32 - sz.height as i32 - (48.0 * scale) as i32).max(0);
            let _ = w.set_position(tauri::Position::Physical(tauri::PhysicalPosition { x, y }));
        }
    }
}

fn show_window(label: &str) {
    let app = app_handle();
    if let Some(w) = app.get_webview_window(label) {
        if label == "float" {
            position_float(&w);
        }
        let _ = w.show();
        let _ = w.set_focus();
    }
}

fn position_float(w: &tauri::WebviewWindow) {
    let st = state();
    let cfg = st.cfg.lock().unwrap();
    if let Some((x, y)) = cfg.float_pos {
        let _ = w.set_position(tauri::Position::Physical(tauri::PhysicalPosition { x, y }));
    } else {
        drop(cfg);
        place_bottom_right("float");
    }
}

/// 完整提醒：提示音 + 系统通知 + 右下角快捷记录窗
fn full_remind(title: &str, body: &str, sug: i64, cup: i64) {
    let st = state();
    let sound_on = st.cfg.lock().unwrap().settings.sound_enabled;
    if sound_on {
        sound::play_chime();
    }
    notify(title, body);
    let _ = app_handle().emit(
        "show-toast",
        serde_json::json!({ "title": title, "body": body, "sug": sug, "cup": cup }),
    );
    place_bottom_right("toast");
    show_window("toast");
}

fn remind(held: Option<String>, escalating: bool) {
    // 先算好所有东西再释放锁，避免持锁时调窗口/事件（会重入锁）
    struct Plan {
        title: String,
        body: String,
        sug: i64,
        cup: i64,
        use_tom: bool,
    }
    let plan = {
        let st = state();
        let _g = DATA_LOCK.lock().unwrap();
        let mut d = st.data.lock().unwrap();
        let cfg = st.cfg.lock().unwrap();
        let now = Local::now().naive_local();
        let remain = d.total - d.drunk;
        let sug = schedule::suggest_amount(&cfg.settings, &d, now);
        d.next_remind = None;
        data::save_data(&d);
        let titles = schedule::REMIND_TITLES
            .iter()
            .find(|(k, _)| *k == schedule::stage_of(&d))
            .map(|(_, t)| *t)
            .unwrap_or(&["该喝水啦"]);
        let title = titles
            .choose(&mut rand::thread_rng())
            .unwrap_or(&"该喝水啦")
            .to_string();
        let base = format!("建议这次喝 {} ml（今天还差 {} ml）", sug, remain);
        let body = match held.as_deref() {
            Some("away") => format!("欢迎回来！{}", base),
            Some("busy") => format!("忙完了？{}", base),
            _ => base,
        };
        let use_tom = cfg.float_enabled && cfg.tom_remind && !escalating;
        let plan = Plan { title, body, sug, cup: cfg.settings.cup_ml, use_tom };
        if use_tom {
            *st.tom_pending.lock().unwrap() = Some(TomPending {
                at: std::time::Instant::now(),
                drunk: d.drunk,
                held,
                stage: 0,
            });
        }
        plan
    };
    if plan.use_tom {
        // 悬浮窗开着：先让 Tom 自己举牌提醒，3 分钟没喝再发系统通知
        let _ = app_handle().emit(
            "tom-remind",
            serde_json::json!({ "stage": 0, "title": plan.title, "sug": plan.sug }),
        );
        show_window("float");
        return;
    }
    full_remind(&plan.title, &plan.body, plan.sug, plan.cup);
}

/// Tom 举牌后的升级：60 秒中提示 → 180 秒补系统通知
fn tom_escalate_tick() {
    let st = state();
    let pending = st.tom_pending.lock().unwrap().take();
    let Some(p) = pending else { return };
    let elapsed = p.at.elapsed().as_secs();
    let drunk_now = st.data.lock().unwrap().drunk;
    if drunk_now > p.drunk {
        return; // 已经喝了
    }
    if elapsed >= 180 {
        st.escalating.store(true, std::sync::atomic::Ordering::SeqCst);
        remind(p.held, true);
        st.escalating.store(false, std::sync::atomic::Ordering::SeqCst);
        let _ = app_handle().emit("tom-remind", serde_json::json!({ "stage": 99 })); // 结束举牌
    } else {
        if elapsed >= 60 && p.stage == 0 {
            let cfg = st.cfg.lock().unwrap();
            let d = st.data.lock().unwrap();
            let now = Local::now().naive_local();
            let sug = schedule::suggest_amount(&cfg.settings, &d, now);
            let _ = app_handle().emit(
                "tom-remind",
                serde_json::json!({ "stage": 1, "title": "该喝水啦", "sug": sug }),
            );
            *st.tom_pending.lock().unwrap() = Some(TomPending { stage: 1, ..p });
        } else {
            *st.tom_pending.lock().unwrap() = Some(p);
        }
    }
}

// ---------- 心跳 ----------

fn check_tick() {
    let st = state();
    tom_escalate_tick();

    {
        let _g = DATA_LOCK.lock().unwrap();
        let mut d = st.data.lock().unwrap();
        let cfg = st.cfg.lock().unwrap();

        // 跨天：归档 + 重置（先做完再释放锁，避免持锁重入）
        let rolled = if d.date != data::today_str() {
            *d = data::load_data(&cfg.settings);
            *st.held.lock().unwrap() = None;
            *st.tom_pending.lock().unwrap() = None;
            st.day_cache.lock().unwrap().clear();
            true
        } else {
            false
        };
        drop(cfg);
        drop(d);
        drop(_g);
        if rolled {
            emit_state();
            return;
        }

        // 重新加锁继续检查（上一轮的锁已全部释放，避免嵌套/重入）
        let _g2 = DATA_LOCK.lock().unwrap();
        let mut d = st.data.lock().unwrap();
        let cfg = st.cfg.lock().unwrap();
        let r: Option<Option<String>> = (|| {
            let now = Local::now().naive_local();
            let (ws, we) = schedule::work_window(&cfg.settings, now);
            // 休息日 / 工作时间外 / 午休：静默
            if !schedule::is_workday(&cfg.settings, &d, now) || now < ws || now >= we {
                *st.held.lock().unwrap() = None;
                if d.next_remind.is_some() {
                    d.next_remind = None;
                    data::save_data(&d);
                }
                return None;
            }
            if schedule::is_lunch(&cfg.settings, now) {
                *st.held.lock().unwrap() = None;
                if d.next_remind.is_some() {
                    d.next_remind = None;
                    data::save_data(&d);
                }
                return None;
            }
            if d.paused || d.drunk >= d.total {
                return None;
            }
            if d.next_remind.is_none() {
                schedule::schedule_next(&cfg.settings, &mut d, now);
                data::save_data(&d);
                return Some(None); // 需要 emit
            }
            let nt = d
                .next_remind
                .as_deref()
                .and_then(|s| NaiveDateTime::parse_from_str(s, "%Y-%m-%dT%H:%M:%S").ok());
            let Some(nt) = nt else {
                d.next_remind = None;
                data::save_data(&d);
                return None;
            };
            if now < nt {
                return None;
            }
            // 到点但人不方便：先压着，回来补一次
            if let Some(reason) = winapi::away_reason(cfg.settings.idle_min) {
                *st.held.lock().unwrap() = Some(reason.to_string());
                return None;
            }
            Some(st.held.lock().unwrap().take())
        })();
        drop(cfg);
        drop(d);
        drop(_g2);
        match r {
            Some(ref held) => {
                if held.is_none() {
                    emit_state(); // 刚排程，需要刷新
                } else {
                    remind(held.clone(), false);
                }
            }
            None => {}
        }
    }
}

fn weekly_report_tick() {
    let st = state();
    let now = Local::now().naive_local();
    let (cfg, d) = (st.cfg.lock().unwrap().clone(), st.data.lock().unwrap().clone());
    if !schedule::is_workday(&cfg.settings, &d, now) {
        return;
    }
    if now < schedule::work_window(&cfg.settings, now).0 {
        return;
    }
    let monday = now.date() - Duration::days(now.weekday().num_days_from_monday() as i64);
    let key = monday.format("%Y-%m-%d").to_string();
    if cfg.last_week_report.as_deref() == Some(&key) {
        return;
    }
    {
        let _g = DATA_LOCK.lock().unwrap();
        let mut cfgm = st.cfg.lock().unwrap();
        cfgm.last_week_report = Some(key);
        data::save_config(&cfgm);
    }
    let (met, days, avg) = data::week_summary(monday - Duration::days(7), &cfg.settings);
    if days > 0 {
        let d2 = st.data.lock().unwrap().clone();
        let s = streak_of(st, &d2, &cfg);
        notify(
            "上周喝水小结",
            &format!("{} 个工作日里达标 {} 天，日均 {} ml。当前连续达标 {} 天", days, met, avg, s),
        );
    }
}

fn tick_loop() {
    let mut n = 0u32;
    loop {
        if state().stop.load(std::sync::atomic::Ordering::SeqCst) {
            break;
        }
        n += 1;
        if n % 5 == 0 {
            let r = std::panic::catch_unwind(|| {
                check_tick();
                weekly_report_tick();
            });
            if let Err(e) = r {
                data::log_error(&format!("tick panic: {:?}", e));
            }
        }
        std::thread::sleep(std::time::Duration::from_secs(1));
    }
}

// ---------- Tauri commands ----------

#[tauri::command]
fn cmd_get_state() -> StateDto {
    build_state_dto()
}

#[tauri::command]
fn cmd_record(amount: i64, kind: String) -> RecordResult {
    do_record(amount, &kind)
}

#[tauri::command]
fn cmd_undo() -> Option<String> {
    let label = do_undo();
    if let Some(ref l) = label {
        notify("已撤销", l);
    }
    label
}

#[tauri::command]
fn cmd_snooze(minutes: i64) {
    do_snooze(minutes);
    // 关掉提醒窗/举牌
    if let Some(w) = app_handle().get_webview_window("toast") {
        let _ = w.hide();
    }
    let _ = app_handle().emit("tom-remind", serde_json::json!({ "stage": 99 }));
}

#[tauri::command]
fn cmd_toggle_pause() -> StateDto {
    let st = state();
    {
        let _g = DATA_LOCK.lock().unwrap();
        let mut d = st.data.lock().unwrap();
        d.paused = !d.paused;
        if !d.paused {
            d.next_remind = None;
        }
        data::save_data(&d);
    }
    emit_state();
    build_state_dto()
}

#[tauri::command]
fn cmd_toggle_dayoff() -> StateDto {
    let st = state();
    {
        let _g = DATA_LOCK.lock().unwrap();
        let mut d = st.data.lock().unwrap();
        d.day_off = !d.day_off;
        d.next_remind = None;
        data::save_data(&d);
    }
    emit_state();
    build_state_dto()
}

#[tauri::command]
fn cmd_toggle_bonus() -> StateDto {
    let st = state();
    let total;
    {
        let _g = DATA_LOCK.lock().unwrap();
        let mut d = st.data.lock().unwrap();
        let cfg = st.cfg.lock().unwrap();
        let base = d.total - d.bonus;
        d.bonus = if d.bonus > 0 { 0 } else { cfg.settings.bonus_ml };
        d.total = base + d.bonus;
        d.next_remind = None;
        total = d.total;
        data::save_data(&d);
    }
    emit_state();
    notify("今天目标已调整", &format!("今天的目标是 {} ml", total));
    build_state_dto()
}

#[tauri::command]
fn cmd_get_settings() -> Settings {
    state().cfg.lock().unwrap().settings.clone()
}

#[tauri::command]
fn cmd_save_settings(s: Settings) -> Result<(), String> {
    let st = state();
    let clean = s.sanitized();
    {
        let _g = DATA_LOCK.lock().unwrap();
        let mut cfg = st.cfg.lock().unwrap();
        let hotkey_changed = cfg.settings.hotkey_enabled != clean.hotkey_enabled;
        cfg.settings = clean;
        cfg.setup_done = true;
        data::save_config(&cfg);
        let mut d = st.data.lock().unwrap();
        // 今天的目标跟着改（保留 bonus 加量部分）
        d.total = cfg.settings.goal_ml + d.bonus;
        d.next_remind = None;
        data::save_data(&d);
        drop(cfg);
        if hotkey_changed {
            apply_hotkey();
        }
    }
    st.day_cache.lock().unwrap().clear();
    emit_state();
    Ok(())
}

#[tauri::command]
fn cmd_get_history(days: i64) -> Vec<DayData> {
    let mut h = data::load_history(days);
    h.sort_by(|a, b| a.date.cmp(&b.date));
    h
}

#[tauri::command]
fn cmd_get_today() -> DayData {
    state().data.lock().unwrap().clone()
}

#[derive(Serialize)]
struct MonthDay {
    date: String,
    drunk: i64,
    total: i64,
    day_off: bool,
    is_workday: bool,
    has_record: bool,
}

#[tauri::command]
fn cmd_get_month(year: i32, month: u32) -> Vec<MonthDay> {
    let st = state();
    let cfg = st.cfg.lock().unwrap().clone();
    let all = data::load_history(400);
    let map: HashMap<&str, &DayData> = all.iter().map(|h| (h.date.as_str(), h)).collect();
    let first = NaiveDate::from_ymd_opt(year, month, 1).unwrap();
    let mut out = vec![];
    let mut day = first;
    while day.month() == month {
        let key = day.format("%Y-%m-%d").to_string();
        let wd = day.weekday().num_days_from_monday();
        let is_wd = cfg.settings.workdays.contains(&wd);
        if let Some(h) = map.get(key.as_str()) {
            out.push(MonthDay {
                date: key,
                drunk: h.drunk,
                total: h.total,
                day_off: h.day_off,
                is_workday: is_wd && !h.day_off,
                has_record: true,
            });
        } else {
            // 今天的数据（还没归档）
            let d = st.data.lock().unwrap();
            if d.date == key {
                out.push(MonthDay {
                    date: key,
                    drunk: d.drunk,
                    total: d.total,
                    day_off: d.day_off,
                    is_workday: is_wd && !d.day_off,
                    has_record: true,
                });
            } else {
                out.push(MonthDay {
                    date: key,
                    drunk: 0,
                    total: cfg.settings.goal_ml,
                    day_off: false,
                    is_workday: is_wd,
                    has_record: false,
                });
            }
        }
        day += Duration::days(1);
    }
    out
}

#[tauri::command]
fn cmd_export_csv() -> Result<String, String> {
    let d = state().data.lock().unwrap().clone();
    data::export_csv(Some(&d)).map(|p| p.to_string_lossy().to_string())
}

#[tauri::command]
fn cmd_get_log() -> String {
    let path = data::data_dir().join("error.log");
    let text = std::fs::read_to_string(&path).unwrap_or_default();
    // 只取最后 300 行
    let lines: Vec<&str> = text.lines().collect();
    let start = lines.len().saturating_sub(300);
    lines[start..].join("\n")
}

#[tauri::command]
fn cmd_set_float_enabled(on: bool) {
    let st = state();
    {
        let _g = DATA_LOCK.lock().unwrap();
        let mut cfg = st.cfg.lock().unwrap();
        cfg.float_enabled = on;
        data::save_config(&cfg);
    }
    if on {
        show_window("float");
    } else if let Some(w) = app_handle().get_webview_window("float") {
        let _ = w.hide();
    }
    emit_state();
}

#[tauri::command]
fn cmd_set_float_pos(x: i32, y: i32) {
    let st = state();
    let _g = DATA_LOCK.lock().unwrap();
    let mut cfg = st.cfg.lock().unwrap();
    cfg.float_pos = Some((x, y));
    data::save_config(&cfg);
}

#[tauri::command]
fn cmd_get_float_pos() -> Option<(i32, i32)> {
    state().cfg.lock().unwrap().float_pos
}

#[derive(serde::Serialize)]
struct MonitorInfoDto {
    x: i32,
    y: i32,
    width: u32,
    height: u32,
    scale_factor: f64,
}

#[tauri::command]
fn cmd_get_monitor_info() -> Option<MonitorInfoDto> {
    if let Some(w) = app_handle().get_webview_window("float") {
        if let Ok(Some(mon)) = w.current_monitor() {
            let pos = mon.position();
            let size = mon.size();
            return Some(MonitorInfoDto {
                x: pos.x,
                y: pos.y,
                width: size.width,
                height: size.height,
                scale_factor: mon.scale_factor(),
            });
        }
    }
    None
}

#[tauri::command]
fn cmd_set_float_bounds(x: i32, y: i32, width: u32, height: u32) {
    if let Some(w) = app_handle().get_webview_window("float") {
        let _ = w.set_size(tauri::Size::Physical(tauri::PhysicalSize { width, height }));
        let _ = w.set_position(tauri::Position::Physical(tauri::PhysicalPosition { x, y }));
    }
}

#[tauri::command]
fn cmd_set_window_pos(label: String, x: i32, y: i32) {
    if let Some(w) = app_handle().get_webview_window(&label) {
        let _ = w.set_position(tauri::Position::Physical(tauri::PhysicalPosition { x, y }));
    }
}

#[tauri::command]
fn cmd_set_anim_level(level: String) {
    if ["quiet", "normal", "lively"].contains(&level.as_str()) {
        let st = state();
        let _g = DATA_LOCK.lock().unwrap();
        let mut cfg = st.cfg.lock().unwrap();
        cfg.anim_level = level;
        data::save_config(&cfg);
    }
    emit_state();
}

#[tauri::command]
fn cmd_set_tom_remind(on: bool) {
    let st = state();
    let _g = DATA_LOCK.lock().unwrap();
    let mut cfg = st.cfg.lock().unwrap();
    cfg.tom_remind = on;
    data::save_config(&cfg);
    emit_state();
}

#[tauri::command]
fn cmd_set_sound(on: bool) {
    let st = state();
    let _g = DATA_LOCK.lock().unwrap();
    let mut cfg = st.cfg.lock().unwrap();
    cfg.settings.sound_enabled = on;
    data::save_config(&cfg);
    emit_state();
}

#[tauri::command]
fn cmd_play_sound() {
    sound::play_chime();
}

#[tauri::command]
fn cmd_set_autostart(on: bool) -> Result<(), String> {
    use tauri_plugin_autostart::ManagerExt;
    let r = if on {
        app_handle().autolaunch().enable()
    } else {
        app_handle().autolaunch().disable()
    };
    r.map_err(|e| e.to_string())?;
    // 记录用户主动选择：手动关过之后，首次自启逻辑不再打扰
    let st = state();
    let _g = DATA_LOCK.lock().unwrap();
    let mut cfg = st.cfg.lock().unwrap();
    cfg.autostart_opt_out = !on;
    data::save_config(&cfg);
    emit_state();
    Ok(())
}

#[tauri::command]
fn cmd_reset_today() {
    let st = state();
    {
        let _g = DATA_LOCK.lock().unwrap();
        let mut d = st.data.lock().unwrap();
        d.drunk = 0;
        d.logs.clear();
        d.next_remind = None;
        data::save_data(&d);
    }
    emit_state();
}

#[tauri::command]
fn cmd_show_window(label: String) {
    show_window(&label);
}

#[tauri::command]
fn cmd_hide_window(label: String) {
    if let Some(w) = app_handle().get_webview_window(&label) {
        let _ = w.hide();
    }
}

#[tauri::command]
fn cmd_quit() {
    do_quit();
}

fn do_quit() {
    state().stop.store(true, std::sync::atomic::Ordering::SeqCst);
    app_handle().exit(0);
}

// ---------- 全局快捷键 ----------

fn apply_hotkey() {
    use tauri_plugin_global_shortcut::{GlobalShortcutExt, ShortcutState};
    let app = app_handle();
    let enabled = state().cfg.lock().unwrap().settings.hotkey_enabled;
    // 先注销再注册，避免重复注册报错
    let _ = app.global_shortcut().unregister("ctrl+alt+w");
    if enabled {
        let r = app.global_shortcut().on_shortcut("ctrl+alt+w", |_app, _shortcut, event| {
            if event.state == ShortcutState::Pressed {
                on_hotkey();
            }
        });
        if let Err(e) = r {
            data::log_error(&format!("hotkey register failed: {}", e));
        }
    }
}

fn on_hotkey() {
    let cup = state().cfg.lock().unwrap().settings.cup_ml;
    let r = do_record(cup, "water");
    notify("已记录", &format!("+{} ml（Ctrl+Alt+W），今天共 {} ml", cup, r.drunk));
}

// ---------- 托盘菜单事件 ----------

fn freq_amount_for(i: usize) -> Option<i64> {
    let st = state();
    let cfg = st.cfg.lock().unwrap().clone();
    let d = st.data.lock().unwrap().clone();
    freq_amounts(st, &d, &cfg).into_iter().nth(i)
}

fn handle_menu(id: &str) {
    let st = state();
    let cup = st.cfg.lock().unwrap().settings.cup_ml;
    match id {
        "drink_cup" => {
            do_record(cup, "water");
        }
        "drink_half" => {
            let h = schedule::half_cup(&st.cfg.lock().unwrap().settings);
            do_record(h, "water");
        }
        "drink_sip" => {
            do_record(schedule::SIP_ML, "water");
        }
        "drink_custom" => show_window("custom"),
        "undo" => {
            if let Some(l) = do_undo() {
                notify("已撤销", &l);
            }
        }
        "chart" => show_window("chart"),
        "pause" => {
            cmd_toggle_pause();
        }
        "dayoff" => {
            cmd_toggle_dayoff();
        }
        "settings" => show_window("settings"),
        "month" => show_window("month"),
        "export" => match cmd_export_csv() {
            Ok(p) => notify("导出成功", &format!("已保存到 {}", p)),
            Err(e) => notify("导出失败", &e),
        },
        "bonus" => {
            cmd_toggle_bonus();
        }
        "tom_remind" => {
            let on = !st.cfg.lock().unwrap().tom_remind;
            cmd_set_tom_remind(on);
        }
        "float" => {
            let on = !st.cfg.lock().unwrap().float_enabled;
            cmd_set_float_enabled(on);
        }
        "autostart" => {
            let on = !is_autostart();
            if let Err(e) = cmd_set_autostart(on) {
                notify("开机自启设置失败", &e);
            }
        }
        "trayhelp" => {
            use tauri_plugin_dialog::{DialogExt, MessageDialogKind};
            app_handle()
                .dialog()
                .message("图标藏在任务栏右下角的「^」里：点一下 ^，把蓝色的水滴图标拖出来，以后就一直在外面了。")
                .kind(MessageDialogKind::Info)
                .title("托盘图标找不到？")
                .show(|_| {});
        }
        "reset" => {
            use tauri_plugin_dialog::{DialogExt, MessageDialogKind};
            app_handle()
                .dialog()
                .message("确定清空今天的所有喝水记录吗？")
                .kind(MessageDialogKind::Warning)
                .title("重置今日")
                .buttons(tauri_plugin_dialog::MessageDialogButtons::YesNo)
                .show(|yes| {
                    if yes {
                        cmd_reset_today();
                    }
                });
        }
        "quit" => do_quit(),
        _ => {
            if let Some(rest) = id.strip_prefix("drink_q_") {
                if let Ok(amt) = rest.parse::<i64>() {
                    do_record(amt, "water");
                }
            } else if let Some(rest) = id.strip_prefix("drink_freq_") {
                if let Ok(i) = rest.parse::<usize>() {
                    if let Some(amt) = freq_amount_for(i) {
                        do_record(amt, "water");
                    }
                }
            } else if let Some(k) = id.strip_prefix("drink_kind_") {
                do_record(cup, k);
            } else if let Some(k) = id.strip_prefix("anim_") {
                cmd_set_anim_level(k.to_string());
            }
        }
    }
}

// ---------- setup / main ----------

fn ensure_autostart_first_run() {
    // 首次运行默认开启开机自启（用户手动关过就不再打扰）
    let st = state();
    let cfg = st.cfg.lock().unwrap();
    if !cfg.setup_done && !cfg.autostart_opt_out && !is_autostart() {
        drop(cfg);
        use tauri_plugin_autostart::ManagerExt;
        let _ = app_handle().autolaunch().enable();
    }
}

pub fn run() {
    let silent = std::env::args().any(|a| a == "--silent" || a == "--autostart");
    // 预热 state（读配置/数据）
    let _ = state();

    tauri::Builder::default()
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_autostart::init(
            tauri_plugin_autostart::MacosLauncher::LaunchAgent,
            Some(vec!["--silent"]),
        ))
        .plugin(tauri_plugin_global_shortcut::Builder::new().build())
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            // 已有实例在跑：提示一下，不重复启动
            use tauri_plugin_notification::NotificationExt;
            let _ = app
                .notification()
                .builder()
                .title("喝水提醒")
                .body("已经在运行了（右下角托盘里找它）")
                .show();
        }))
        .setup(move |app| {
            let handle = app.handle().clone();
            APP.set(handle).ok();

            // 托盘（句柄必须常驻：drop 会导致图标消失）
            let d = state().data.lock().unwrap().clone();
            let icon = tray::tray_image(tray_pct(&d));
            let tray_icon = tauri::tray::TrayIconBuilder::with_id("main")
                .icon(icon)
                .show_menu_on_left_click(false) // 左键 = 打开曲线，右键 = 菜单
                .tooltip(format!(
                    "{}/{} ml  v{}",
                    d.drunk,
                    d.total,
                    env!("CARGO_PKG_VERSION")
                ))
                .on_menu_event(|_app, event| {
                    handle_menu(event.id().as_ref());
                })
                .on_tray_icon_event(|_tray, event| {
                    use tauri::tray::{MouseButton, MouseButtonState, TrayIconEvent};
                    if let TrayIconEvent::Click {
                        button: MouseButton::Left,
                        button_state: MouseButtonState::Up,
                        ..
                    } = event
                    {
                        show_window("chart");
                    }
                })
                .build(app)?;
            // 句柄泄漏持有：TrayIcon drop 会导致图标消失，泄漏这一个句柄是官方推荐做法
            std::mem::forget(tray_icon);
            refresh_tray();

            // 快捷键按设置启用
            apply_hotkey();

            // 心跳线程
            std::thread::spawn(|| tick_loop());

            ensure_autostart_first_run();

            if !silent {
                std::thread::spawn(|| {
                    std::thread::sleep(std::time::Duration::from_millis(1200));
                    let cfg = state().cfg.lock().unwrap();
                    notify(
                        "喝水提醒已启动",
                        &format!("已常驻右下角托盘，{} 开始提醒", cfg.settings.work_start),
                    );
                });
            }
            // 首次运行：弹设置面板 + 欢迎说明
            if !state().cfg.lock().unwrap().setup_done {
                let app_h = app.handle().clone();
                std::thread::spawn(move || {
                    std::thread::sleep(std::time::Duration::from_millis(1800));
                    if let Some(w) = app_h.get_webview_window("settings") {
                        let _ = w.show();
                        let _ = w.set_focus();
                    }
                    std::thread::sleep(std::time::Duration::from_millis(1200));
                    let (cup_ml, days, work_start, work_end, lunch, goal_ml) = {
                        let cfg = state().cfg.lock().unwrap();
                        let s = &cfg.settings;
                        let days: Vec<String> = s.workdays.iter().map(|i| format!("周{}", ["一","二","三","四","五","六","日"][*i as usize])).collect();
                        let lunch = if s.lunch_start == s.lunch_end { String::new() } else { format!("午休 {}-{} 不打扰，", s.lunch_start, s.lunch_end) };
                        (s.cup_ml, days.join("、"), s.work_start.clone(), s.work_end.clone(), lunch, s.goal_ml)
                    };
                    use tauri_plugin_dialog::{DialogExt, MessageDialogKind};
                    app_h.dialog().message(format!(
                        "喝水提醒已启动（托盘常驻版）。\n\n托盘水滴图标（可能藏在 ▲ 里）：\n   右键 —— 菜单，记录喝水\n   左键 —— 今日曲线\n   Ctrl+Alt+W —— 任何时候一键记一杯（{} ml）\n\n桌面悬浮窗 Tom（可在菜单里打开）：\n   单击 —— 戳他一下\n   按住 —— 倒水（松手记录）\n   右键 —— 快捷记录\n   拖动 —— 挪位置（会自动记住）\n\n提醒：{} {}-{} 之间按你的进度提醒；\n{}下班后和休息日静默；离开电脑或全屏开会时先不打扰，回来后补一次。\n\n工作时段目标 {} ml，已自动开启开机自启。",
                        cup_ml, days, work_start, work_end, lunch, goal_ml))
                        .kind(MessageDialogKind::Info)
                        .title("喝水提醒 · 首次运行")
                        .show(|_| {});
                });
            }
            // 悬浮窗：按配置决定是否显示
            if state().cfg.lock().unwrap().float_enabled {
                show_window("float");
            }

            Ok(())
        })
        .on_window_event(|window, event| {
            use tauri::WindowEvent;
            match event {
                WindowEvent::CloseRequested { api, .. } => {
                    let label = window.label().to_string();
                    if label != "main" {
                        // 拦截关闭，改为隐藏（main 窗口本来就不可见）
                        api.prevent_close();
                        let _ = window.hide();
                    }
                }
                WindowEvent::Moved(pos) => {
                    if window.label() == "float" {
                        use std::sync::atomic::{AtomicU64, Ordering};
                        static DRAG_TIMER: AtomicU64 = AtomicU64::new(0);
                        let gen = DRAG_TIMER.fetch_add(1, Ordering::Relaxed) + 1;
                        let app = window.app_handle().clone();
                        let x = pos.x;
                        let y = pos.y;
                        std::thread::spawn(move || {
                            std::thread::sleep(std::time::Duration::from_millis(200));
                            if DRAG_TIMER.load(Ordering::Relaxed) == gen {
                                let _ = app.emit("float-drag-end", serde_json::json!({ "x": x, "y": y }));
                            }
                        });
                    }
                }
                _ => {}
            }
        })
        .invoke_handler(tauri::generate_handler![
            cmd_get_state,
            cmd_record,
            cmd_undo,
            cmd_snooze,
            cmd_toggle_pause,
            cmd_toggle_dayoff,
            cmd_toggle_bonus,
            cmd_get_settings,
            cmd_save_settings,
            cmd_get_history,
            cmd_get_today,
            cmd_get_month,
            cmd_export_csv,
            cmd_get_log,
            cmd_set_float_enabled,
            cmd_get_float_pos,
            cmd_set_float_pos,
            cmd_get_monitor_info,
            cmd_set_float_bounds,
            cmd_set_window_pos,
            cmd_set_anim_level,
            cmd_set_tom_remind,
            cmd_set_sound,
            cmd_play_sound,
            cmd_set_autostart,
            cmd_reset_today,
            cmd_show_window,
            cmd_hide_window,
            cmd_quit,
        ])
        .run(tauri::generate_context!())
        .expect("tauri run failed");
}

fn main() {
    // 单实例由 tauri-plugin-single-instance 保证
    run();
}
