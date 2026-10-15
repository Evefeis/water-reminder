//! 提醒调度纯逻辑（Python 版 schedule_next / suggest_amount 等的逐行移植）
//! 无 IO、无 Tauri 依赖，可在宿主机上单测。

use crate::data::{log_dt, DayData, LogEntry, Settings};
use chrono::{Datelike, Duration, NaiveDateTime, Timelike};

pub const BASE_INTERVAL_MIN: f64 = 55.0;
pub const MIN_INTERVAL_MIN: f64 = 20.0;
pub const MAX_INTERVAL_MIN: f64 = 75.0;
pub const SIP_ML: i64 = 50;
pub const QUICK_CUPS: [i64; 5] = [100, 150, 200, 250, 500];

pub const REMIND_TITLES: [(&str, &[&str]); 4] = [
    ("s1", &["Tom 渴坏了", "嗓子要冒烟了", "先喝口水再干活"]),
    ("s2", &["该喝水啦", "Tom 想喝水了", "起来接杯水吧"]),
    ("s3", &["已经过半，继续", "喝口水，歇一下", "Tom 说再来一杯"]),
    ("s4", &["快到目标了", "最后几口", "再喝一点就达标"]),
];

pub fn kind_name(k: &str) -> &'static str {
    match k {
        "tea" => "茶",
        "coffee" => "咖啡",
        "milk" => "牛奶",
        _ => "水",
    }
}

fn at(now: NaiveDateTime, hm: (u32, u32)) -> NaiveDateTime {
    now.date()
        .and_hms_opt(hm.0, hm.1, 0)
        .unwrap_or(now)
}

pub fn work_window(s: &Settings, now: NaiveDateTime) -> (NaiveDateTime, NaiveDateTime) {
    (at(now, s.work_start_hm()), at(now, s.work_end_hm()))
}

pub fn lunch_window(s: &Settings, now: NaiveDateTime) -> (NaiveDateTime, NaiveDateTime) {
    (at(now, s.lunch_start_hm()), at(now, s.lunch_end_hm()))
}

pub fn is_lunch(s: &Settings, now: NaiveDateTime) -> bool {
    let (ls, le) = lunch_window(s, now);
    ls <= now && now < le
}

fn overlap_min(a0: NaiveDateTime, a1: NaiveDateTime, b0: NaiveDateTime, b1: NaiveDateTime) -> f64 {
    let s = a0.max(b0);
    let e = a1.min(b1);
    ((e - s).num_seconds() as f64 / 60.0).max(0.0)
}

/// 从上班到现在扣掉午休的有效工作分钟
pub fn effective_elapsed_min(s: &Settings, now: NaiveDateTime, ws: NaiveDateTime) -> f64 {
    let (ls, le) = lunch_window(s, now);
    let elapsed = (now - ws).num_seconds() as f64 / 60.0;
    if elapsed <= 0.0 {
        return 0.0;
    }
    (elapsed - overlap_min(ws, now, ls, le)).max(0.0)
}

/// 全天有效工作分钟（扣午休）
pub fn effective_total_min(s: &Settings, now: NaiveDateTime) -> f64 {
    let (ws, we) = work_window(s, now);
    let (ls, le) = lunch_window(s, now);
    (((we - ws).num_seconds() as f64 / 60.0) - ((le - ls).num_seconds() as f64 / 60.0)).max(1.0)
}

pub fn is_workday(s: &Settings, d: &DayData, now: NaiveDateTime) -> bool {
    if d.day_off {
        return false;
    }
    s.workdays.contains(&now.weekday().num_days_from_monday())
}

/// 从现在到下班的有效剩余分钟（扣掉未发生的午休）
pub fn effective_remaining_min(s: &Settings, now: NaiveDateTime) -> f64 {
    let (ws, we) = work_window(s, now);
    let (ls, le) = lunch_window(s, now);
    let start = now.max(ws);
    if start >= we {
        return 0.0;
    }
    ((we - start).num_seconds() as f64 / 60.0 - overlap_min(start, we, ls, le)).max(0.0)
}

pub fn recent_hour_ml(d: &DayData, now: NaiveDateTime) -> i64 {
    let cut = now - Duration::minutes(60);
    d.logs
        .iter()
        .filter_map(|lg| {
            let t = log_dt(lg, now)?;
            if cut <= t && t <= now {
                Some(lg.amount)
            } else {
                None
            }
        })
        .sum()
}

/// 这次建议喝多少（取整到 50ml）
pub fn suggest_amount(s: &Settings, d: &DayData, now: NaiveDateTime) -> i64 {
    let remain = d.total - d.drunk;
    if remain <= 0 {
        return 0;
    }
    let rem_min = effective_remaining_min(s, now);
    let n = (rem_min / BASE_INTERVAL_MIN).floor() as i64;
    let n = n.max(1);
    let mut sug = ((remain as f64 / n as f64 / 50.0).ceil() * 50.0) as i64;
    sug = sug.max(100).min(s.max_per_remind_ml);
    sug = sug.min(((remain as f64 / 50.0).ceil() * 50.0) as i64);
    let headroom = s.max_per_hour_ml - recent_hour_ml(d, now);
    if headroom < sug {
        sug = (50i64).max(headroom / 50 * 50);
    }
    sug
}

/// 动态排下一次提醒。返回 None = 今天不再提醒。
pub fn schedule_next(s: &Settings, d: &mut DayData, now: NaiveDateTime) -> Option<NaiveDateTime> {
    let (ws, we) = work_window(s, now);
    let (ls, le) = lunch_window(s, now);
    let total_min = effective_total_min(s, now);
    let elapsed_min = effective_elapsed_min(s, now, ws);
    let expected = (elapsed_min / total_min * d.total as f64).min(d.total as f64);
    let deviation = d.drunk as f64 - expected;

    let mut interval = BASE_INTERVAL_MIN;
    if deviation <= -100.0 {
        interval = MIN_INTERVAL_MIN;
    } else if deviation <= -30.0 {
        interval = 35.0;
    } else if deviation >= 150.0 {
        interval = MAX_INTERVAL_MIN;
    } else if deviation >= 60.0 {
        interval = 70.0;
    }
    if d.drunk == 0 && elapsed_min < 30.0 {
        interval = 15.0;
    }
    if recent_hour_ml(d, now) >= s.max_per_hour_ml {
        interval = interval.max(45.0);
    }

    let remaining = d.total - d.drunk;
    let remaining_min = effective_remaining_min(s, now);
    let mut next_time;
    if remaining > 0 && remaining_min <= interval * 3.0 {
        let n = ((remaining_min / interval).floor() as i64).max(1) as f64;
        let mut ni = remaining_min / n;
        ni = ni.max(MIN_INTERVAL_MIN).min(interval);
        next_time = now + Duration::seconds((ni * 60.0) as i64);
    } else {
        next_time = now + Duration::seconds((interval * 60.0) as i64);
    }
    if ls <= next_time && next_time < le {
        next_time = le;
    }
    if next_time >= we {
        // 离下班不足一个最短间隔：今天不再提醒（修复刷屏 bug）
        if (we - now).num_seconds() < (MIN_INTERVAL_MIN * 60.0) as i64 {
            d.next_remind = None;
            return None;
        }
        next_time = we - Duration::minutes(1);
    }
    d.next_remind = Some(next_time.format("%Y-%m-%dT%H:%M:%S").to_string());
    Some(next_time)
}

pub fn next_remind_text(s: &Settings, d: &DayData, now: NaiveDateTime) -> String {
    if d.paused {
        return "提醒已暂停".into();
    }
    if d.drunk >= d.total {
        return "今日目标已达成".into();
    }
    if !is_workday(s, d, now) {
        return "今天休息，不提醒".into();
    }
    let (ws, we) = work_window(s, now);
    if now < ws {
        return format!("{} 开始提醒", s.work_start);
    }
    if now >= we {
        return "已下班，不再提醒".into();
    }
    if is_lunch(s, now) {
        return format!("午休中，{} 后恢复", s.lunch_end);
    }
    let nr = match &d.next_remind {
        Some(x) => x,
        None => {
            return if (we - now).num_seconds() < (MIN_INTERVAL_MIN * 60.0) as i64 {
                "快下班了，今天不再提醒".into()
            } else {
                "正在排程…".into()
            }
        }
    };
    let ntd = match NaiveDateTime::parse_from_str(nr, "%Y-%m-%dT%H:%M:%S") {
        Ok(x) => x,
        Err(_) => return "正在排程…".into(),
    };
    let delta = (ntd - now).num_seconds();
    if delta <= 0 {
        return "现在就该喝了".into();
    }
    let mins = delta / 60;
    if mins >= 60 {
        format!("下次提醒 {} 时 {} 分后", mins / 60, mins % 60)
    } else {
        format!("下次提醒 {} 分钟后", mins)
    }
}

pub fn log_label(lg: &LogEntry, count_other: bool) -> String {
    let raw = if lg.raw > 0 { lg.raw } else { lg.amount };
    let mut txt = format!("+{} ml", raw);
    if lg.kind != "water" {
        txt.push(' ');
        txt.push_str(kind_name(&lg.kind));
        if lg.amount == 0 && !count_other {
            txt.push_str("（不计入）");
        }
    }
    txt
}

pub fn stage_of(d: &DayData) -> &'static str {
    let total = d.total.max(1);
    let pct = d.drunk * 100 / total;
    if pct < 25 {
        "s1"
    } else if pct < 50 {
        "s2"
    } else if pct < 75 {
        "s3"
    } else {
        "s4"
    }
}

pub fn half_cup(s: &Settings) -> i64 {
    SIP_ML.max(s.cup_ml / 2 / 10 * 10)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::data::Settings;

    fn s() -> Settings {
        Settings::default()
    }
    fn day() -> DayData {
        DayData {
            date: "2026-10-12".into(),
            total: 1500,
            drunk: 0,
            logs: vec![],
            next_remind: None,
            paused: false,
            day_off: false,
            bonus: 0,
        }
    }
    fn dt(h: u32, m: u32) -> NaiveDateTime {
        NaiveDateTime::new(
            chrono::NaiveDate::from_ymd_opt(2026, 10, 12).unwrap(),
            chrono::NaiveTime::from_hms_opt(h, m, 0).unwrap(),
        )
    }

    #[test]
    fn effective_time_excludes_lunch() {
        let s = s();
        // 9:00-18:30 共 570 分钟，午休 90 分钟
        assert!((effective_total_min(&s, dt(10, 0)) - 480.0).abs() < 1e-6);
        // 13:00 时：240 分钟过去，扣掉 60 分钟午休 = 180
        let ws = work_window(&s, dt(13, 0)).0;
        assert!((effective_elapsed_min(&s, dt(13, 0), ws) - 180.0).abs() < 1e-6);
    }

    #[test]
    fn schedule_skips_lunch() {
        let s = s();
        let mut d = day();
        // 11:50 排下一次，55 分钟后是 12:45 落进午休 → 应推迟到 13:30
        let nt = schedule_next(&s, &mut d, dt(11, 50)).unwrap();
        assert_eq!((nt.hour(), nt.minute()), (13, 30));
    }

    #[test]
    fn schedule_stops_near_offwork() {
        let s = s();
        let mut d = day();
        // 18:25 距下班 5 分钟 < 20 分钟最短间隔 → 不再提醒
        assert!(schedule_next(&s, &mut d, dt(18, 25)).is_none());
    }

    #[test]
    fn suggest_amount_reasonable() {
        let s = s();
        let d = day();
        // 刚上班一口没喝：剩余 1500，剩余有效 480 分钟 → n=8 → 200ml
        let sug = suggest_amount(&s, &d, dt(9, 5));
        assert_eq!(sug, 200);
    }

    #[test]
    fn stage_boundaries() {
        let mut d = day();
        d.drunk = 374;
        assert_eq!(stage_of(&d), "s1");
        d.drunk = 375;
        assert_eq!(stage_of(&d), "s2");
        d.drunk = 1125;
        assert_eq!(stage_of(&d), "s4");
    }
}
