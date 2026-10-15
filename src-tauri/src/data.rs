//! 数据层：today.json / history/ / config.json / error.log
//! 文件格式与 Python 版完全兼容（~/.water_reminder/），无缝迁移。

use chrono::{Datelike, Local, NaiveDate, NaiveDateTime};
use serde::{Deserialize, Serialize};
use std::fs;
use std::path::PathBuf;
use std::sync::Mutex;

pub const HISTORY_KEEP_DAYS: i64 = 400;

// ---------- 路径 ----------

pub fn data_dir() -> PathBuf {
    let home = std::env::var("USERPROFILE")
        .or_else(|_| std::env::var("HOME"))
        .unwrap_or_else(|_| ".".to_string());
    PathBuf::from(home).join(".water_reminder")
}

fn today_file() -> PathBuf {
    data_dir().join("today.json")
}
fn history_dir() -> PathBuf {
    data_dir().join("history")
}
fn config_file() -> PathBuf {
    data_dir().join("config.json")
}
fn error_log() -> PathBuf {
    data_dir().join("error.log")
}

pub fn log_error(msg: &str) {
    let _ = fs::create_dir_all(data_dir());
    let line = format!(
        "[{}] {}\n",
        Local::now().format("%Y-%m-%d %H:%M:%S"),
        msg
    );
    use std::io::Write;
    if let Ok(mut f) = fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(error_log())
    {
        let _ = f.write_all(line.as_bytes());
    }
}

fn atomic_write(path: &PathBuf, text: &str) -> std::io::Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let tmp = path.with_extension("tmp");
    fs::write(&tmp, text)?;
    fs::rename(&tmp, path)?;
    Ok(())
}

// ---------- 设置 ----------

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Settings {
    pub goal_ml: i64,
    pub work_start: String, // "9:00"
    pub work_end: String,
    pub lunch_start: String,
    pub lunch_end: String,
    pub workdays: Vec<u32>, // 周一=0
    pub cup_ml: i64,
    pub idle_min: i64,
    pub max_per_hour_ml: i64,
    pub max_per_remind_ml: i64,
    pub count_other_drinks: bool,
    pub hotkey_enabled: bool,
    pub bonus_ml: i64,
    pub weight_kg: Option<f64>,
    #[serde(default = "default_true")]
    pub sound_enabled: bool, // 新增：提示音开关（原版写死 beep）
}

fn default_true() -> bool {
    true
}

impl Default for Settings {
    fn default() -> Self {
        Settings {
            goal_ml: 1500,
            work_start: "9:00".into(),
            work_end: "18:30".into(),
            lunch_start: "12:00".into(),
            lunch_end: "13:30".into(),
            workdays: vec![0, 1, 2, 3, 4],
            cup_ml: 300,
            idle_min: 10,
            max_per_hour_ml: 800,
            max_per_remind_ml: 300,
            count_other_drinks: true,
            hotkey_enabled: true,
            bonus_ml: 300,
            weight_kg: None,
            sound_enabled: true,
        }
    }
}

pub fn parse_hm(s: &str) -> Option<(u32, u32)> {
    let s = s.trim();
    let mut it = s.split(':');
    let h: u32 = it.next()?.trim().parse().ok()?;
    let m: u32 = it.next()?.trim().parse().ok()?;
    if it.next().is_some() || h > 23 || m > 59 {
        return None;
    }
    Some((h, m))
}

pub fn hm_str(hm: (u32, u32)) -> String {
    format!("{}:{:02}", hm.0, hm.1)
}

impl Settings {
    /// 校验并钳制：非法值回落默认，绝不让手误写崩提醒主流程
    pub fn sanitized(mut self) -> Self {
        let d = Settings::default();
        let num = |v: i64, lo: i64, hi: i64, fb: i64| {
            if (lo..=hi).contains(&v) {
                v
            } else {
                fb
            }
        };
        self.goal_ml = num(self.goal_ml, 300, 5000, d.goal_ml);
        self.cup_ml = num(self.cup_ml, 50, 2000, d.cup_ml);
        self.idle_min = num(self.idle_min, 1, 240, d.idle_min);
        self.max_per_hour_ml = num(self.max_per_hour_ml, 200, 2000, d.max_per_hour_ml);
        self.max_per_remind_ml = num(self.max_per_remind_ml, 50, 1000, d.max_per_remind_ml);
        self.bonus_ml = num(self.bonus_ml, 0, 2000, d.bonus_ml);
        if let Some(w) = self.weight_kg {
            if !(25.0..=250.0).contains(&w) {
                self.weight_kg = None;
            }
        }
        let ws = parse_hm(&self.work_start).unwrap_or((9, 0));
        let mut we = parse_hm(&self.work_end).unwrap_or((18, 30));
        let mut ws2 = ws;
        if we <= ws2 {
            ws2 = (9, 0);
            we = (18, 30);
        }
        let ls = parse_hm(&self.lunch_start).unwrap_or((12, 0));
        let le = parse_hm(&self.lunch_end).unwrap_or((13, 30));
        // 午休不在工作时段内 = 不午休
        let (ls, le) = if ws2 <= ls && ls <= le && le <= we {
            (ls, le)
        } else {
            (ws2, ws2)
        };
        self.work_start = hm_str(ws2);
        self.work_end = hm_str(we);
        self.lunch_start = hm_str(ls);
        self.lunch_end = hm_str(le);
        let mut days: Vec<u32> = self
            .workdays
            .into_iter()
            .filter(|x| *x <= 6)
            .collect::<std::collections::HashSet<_>>()
            .into_iter()
            .collect();
        days.sort_unstable();
        if days.is_empty() {
            days = d.workdays;
        }
        self.workdays = days;
        self
    }

    pub fn work_start_hm(&self) -> (u32, u32) {
        parse_hm(&self.work_start).unwrap_or((9, 0))
    }
    pub fn work_end_hm(&self) -> (u32, u32) {
        parse_hm(&self.work_end).unwrap_or((18, 30))
    }
    pub fn lunch_start_hm(&self) -> (u32, u32) {
        parse_hm(&self.lunch_start).unwrap_or((12, 0))
    }
    pub fn lunch_end_hm(&self) -> (u32, u32) {
        parse_hm(&self.lunch_end).unwrap_or((13, 30))
    }
}

// ---------- 全局配置（config.json 根对象） ----------

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct AppConfig {
    #[serde(default)]
    pub settings: Settings,
    #[serde(default = "default_true")]
    pub tom_remind: bool,
    #[serde(default = "default_anim")]
    pub anim_level: String, // quiet | normal | lively
    #[serde(default)]
    pub float_enabled: bool,
    #[serde(default)]
    pub float_pos: Option<(i32, i32)>,
    #[serde(default)]
    pub setup_done: bool,
    #[serde(default)]
    pub last_week_report: Option<String>,
    #[serde(default)]
    pub float_demo_done: bool,
    /// 用户手动关过开机自启 → 首次自启逻辑不再打扰
    #[serde(default)]
    pub autostart_opt_out: bool,
}

fn default_anim() -> String {
    "normal".into()
}

// ---------- 今日数据 ----------

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LogEntry {
    pub time: String, // "HH:MM"
    pub amount: i64,  // 计入目标
    pub raw: i64,     // 实际喝的
    pub kind: String, // water|tea|coffee|milk
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DayData {
    pub date: String,
    pub total: i64,
    pub drunk: i64,
    #[serde(default)]
    pub logs: Vec<LogEntry>,
    pub next_remind: Option<String>,
    #[serde(default)]
    pub paused: bool,
    #[serde(default)]
    pub day_off: bool,
    #[serde(default)]
    pub bonus: i64,
}

pub fn today_str() -> String {
    Local::now().format("%Y-%m-%d").to_string()
}

pub fn load_config() -> AppConfig {
    let mut cfg = AppConfig::default();
    if let Ok(text) = fs::read_to_string(config_file()) {
        if let Ok(v) = serde_json::from_str::<serde_json::Value>(&text) {
            // 兼容：settings 可能是部分字段
            if let Ok(s) = serde_json::from_value::<Settings>(
                v.get("settings").cloned().unwrap_or(serde_json::Value::Null),
            ) {
                cfg.settings = s.sanitized();
            }
            if let Some(b) = v.get("tom_remind").and_then(|x| x.as_bool()) {
                cfg.tom_remind = b;
            }
            if let Some(a) = v.get("anim_level").and_then(|x| x.as_str()) {
                if ["quiet", "normal", "lively"].contains(&a) {
                    cfg.anim_level = a.to_string();
                }
            }
            cfg.float_enabled = v
                .get("float_enabled")
                .and_then(|x| x.as_bool())
                .unwrap_or(false);
            if let Some(p) = v.get("float_pos") {
                if let (Some(x), Some(y)) = (p.get(0).and_then(|n| n.as_i64()), p.get(1).and_then(|n| n.as_i64())) {
                    cfg.float_pos = Some((x as i32, y as i32));
                }
            }
            cfg.setup_done = v.get("setup_done").and_then(|x| x.as_bool()).unwrap_or(false);
            cfg.last_week_report = v
                .get("last_week_report")
                .and_then(|x| x.as_str())
                .map(|s| s.to_string());
            cfg.float_demo_done = v
                .get("float_demo_done")
                .and_then(|x| x.as_bool())
                .unwrap_or(false);
        }
    }
    cfg.settings = cfg.settings.sanitized();
    cfg
}

pub fn save_config(cfg: &AppConfig) {
    if let Ok(text) = serde_json::to_string_pretty(cfg) {
        if let Err(e) = atomic_write(&config_file(), &text) {
            log_error(&format!("save_config failed: {}", e));
        }
    }
}

fn archive_day(data: &DayData) {
    if data.date.is_empty() {
        return;
    }
    let path = history_dir().join(format!("{}.json", data.date));
    if path.exists() {
        return; // 已有存档不覆盖（原版同样逻辑）
    }
    if let Ok(text) = serde_json::to_string_pretty(data) {
        if let Err(e) = atomic_write(&path, &text) {
            log_error(&format!("archive_day failed: {}", e));
        }
    }
    // 清理过期存档
    let cutoff = Local::now().date_naive() - chrono::Duration::days(HISTORY_KEEP_DAYS);
    if let Ok(rd) = fs::read_dir(history_dir()) {
        for ent in rd.flatten() {
            let name = ent.file_name().to_string_lossy().to_string();
            if name.len() >= 10 {
                if let Ok(d) = NaiveDate::parse_from_str(&name[..10], "%Y-%m-%d") {
                    if d < cutoff {
                        let _ = fs::remove_file(ent.path());
                    }
                }
            }
        }
    }
}

pub fn load_data(settings: &Settings) -> DayData {
    let t = today_str();
    if today_file().exists() {
        match fs::read_to_string(today_file())
            .ok()
            .and_then(|s| serde_json::from_str::<DayData>(&s).ok())
        {
            Some(data) if data.date == t => return data,
            Some(data) => archive_day(&data),
            None => {
                log_error("today.json 读取失败，保留坏文件后重建");
                let _ = fs::rename(today_file(), data_dir().join("today.broken.json"));
            }
        }
    }
    let data = DayData {
        date: t,
        total: settings.goal_ml,
        drunk: 0,
        logs: vec![],
        next_remind: None,
        paused: false,
        day_off: false,
        bonus: 0,
    };
    save_data(&data);
    data
}

pub fn save_data(data: &DayData) {
    match serde_json::to_string_pretty(data) {
        Ok(text) => {
            if let Err(e) = atomic_write(&today_file(), &text) {
                log_error(&format!("save_data failed: {}", e));
            }
        }
        Err(e) => log_error(&format!("save_data serialize failed: {}", e)),
    }
}

pub fn load_history(limit: i64) -> Vec<DayData> {
    let mut out = vec![];
    let cutoff = Local::now().date_naive() - chrono::Duration::days(limit);
    let Ok(rd) = fs::read_dir(history_dir()) else {
        return out;
    };
    let mut files: Vec<_> = rd
        .flatten()
        .map(|e| e.path())
        .filter(|p| p.extension().map(|x| x == "json").unwrap_or(false))
        .collect();
    files.sort();
    for p in files {
        let name = p.file_name().unwrap_or_default().to_string_lossy();
        if name.len() < 10 {
            continue;
        }
        let Ok(d) = NaiveDate::parse_from_str(&name[..10], "%Y-%m-%d") else {
            continue;
        };
        if d < cutoff {
            continue;
        }
        if let Ok(text) = fs::read_to_string(&p) {
            if let Ok(dd) = serde_json::from_str::<DayData>(&text) {
                out.push(dd);
            }
        }
    }
    out
}

// ---------- 统计 ----------

pub fn log_dt(lg: &LogEntry, now: NaiveDateTime) -> Option<NaiveDateTime> {
    let (h, m) = lg.time.split_once(':')?;
    now.date()
        .and_hms_opt(h.parse().ok()?, m.parse().ok()?, 0)
}

pub fn streak_before_today(settings: &Settings) -> i64 {
    let hist: std::collections::HashMap<String, DayData> = load_history(HISTORY_KEEP_DAYS)
        .into_iter()
        .map(|h| (h.date.clone(), h))
        .collect();
    let mut day = Local::now().date_naive() - chrono::Duration::days(1);
    let mut count = 0i64;
    for _ in 0..HISTORY_KEEP_DAYS {
        let key = day.format("%Y-%m-%d").to_string();
        let h = hist.get(&key);
        let wd = day.weekday().num_days_from_monday();
        if !settings.workdays.contains(&wd) || h.map(|x| x.day_off).unwrap_or(false) {
            day -= chrono::Duration::days(1);
            continue;
        }
        match h {
            Some(x) if x.drunk >= x.total => count += 1,
            _ => break,
        }
        day -= chrono::Duration::days(1);
    }
    count
}

pub fn frequent_amounts(exclude: &[i64], days: i64, k: usize) -> Vec<i64> {
    let mut counter: std::collections::HashMap<i64, i64> = Default::default();
    for h in load_history(days) {
        for lg in &h.logs {
            if lg.kind == "water" {
                let a = if lg.raw > 0 { lg.raw } else { lg.amount };
                if a > 0 && !exclude.contains(&a) {
                    *counter.entry(a).or_insert(0) += 1;
                }
            }
        }
    }
    let mut v: Vec<(i64, i64)> = counter.into_iter().collect();
    v.sort_by(|a, b| b.1.cmp(&a.1).then(a.0.cmp(&b.0)));
    v.into_iter().map(|(a, _)| a).take(k).collect()
}

pub fn week_summary(week_start: NaiveDate, settings: &Settings) -> (i64, i64, i64) {
    let hist: std::collections::HashMap<String, DayData> = load_history(21)
        .into_iter()
        .map(|h| (h.date.clone(), h))
        .collect();
    let (mut met, mut days, mut ml) = (0i64, 0i64, 0i64);
    for i in 0..7 {
        let day = week_start + chrono::Duration::days(i);
        let wd = day.weekday().num_days_from_monday();
        let key = day.format("%Y-%m-%d").to_string();
        let Some(h) = hist.get(&key) else { continue };
        if !settings.workdays.contains(&wd) || h.day_off {
            continue;
        }
        days += 1;
        ml += h.drunk;
        if h.drunk >= h.total {
            met += 1;
        }
    }
    (met, days, if days > 0 { ml / days } else { 0 })
}

pub fn export_csv(today: Option<&DayData>) -> Result<PathBuf, String> {
    let kind_name = |k: &str| match k {
        "tea" => "茶",
        "coffee" => "咖啡",
        "milk" => "牛奶",
        _ => "水",
    };
    let mut days = load_history(HISTORY_KEEP_DAYS);
    if let Some(t) = today {
        days.retain(|h| h.date != t.date);
        days.push(t.clone());
    }
    days.sort_by(|a, b| a.date.cmp(&b.date));
    let mut csv = String::from("日期,时间,饮品,数量(ml),计入目标(ml),当日目标(ml)\n");
    for h in &days {
        for lg in &h.logs {
            csv.push_str(&format!(
                "{},{},{},{},{},{}\n",
                h.date, lg.time, kind_name(&lg.kind), lg.raw, lg.amount, h.total
            ));
        }
    }
    let desk = std::env::var("USERPROFILE")
        .map(PathBuf::from)
        .unwrap_or_else(|_| data_dir())
        .join("Desktop");
    let out_dir = if desk.exists() { desk } else { data_dir() };
    let path = out_dir.join(format!("喝水记录_{}.csv", Local::now().format("%Y%m%d")));
    // utf-8-sig 让 Excel 直接打开不乱码
    let mut bytes = vec![0xEF, 0xBB, 0xBF];
    bytes.extend_from_slice(csv.as_bytes());
    fs::write(&path, bytes).map_err(|e| e.to_string())?;
    Ok(path)
}

// 全局单例锁：所有读写串行化（替代 Python 的 DATA_LOCK）
pub static DATA_LOCK: Mutex<()> = Mutex::new(());
