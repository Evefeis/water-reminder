//! Windows 用户状态检测：空闲秒数 / 是否全屏忙碌（开会、演示、锁屏）
//! 非 Windows 平台返回保守默认值。

#[cfg(windows)]
mod imp {
    use windows::Win32::System::SystemInformation::GetTickCount64;
    use windows::Win32::UI::Input::KeyboardAndMouse::{GetLastInputInfo, LASTINPUTINFO};
    use windows::Win32::UI::Shell::SHQueryUserNotificationState;

    pub fn idle_seconds() -> f64 {
        unsafe {
            let mut li = LASTINPUTINFO::default();
            li.cbSize = std::mem::size_of::<LASTINPUTINFO>() as u32;
            if GetLastInputInfo(&mut li).0 == 0 {
                return 0.0;
            }
            GetTickCount64().wrapping_sub(li.dwTime as u64) as f64 / 1000.0
        }
    }

    pub fn user_busy() -> bool {
        unsafe {
            // 1 不在/锁屏 2 全屏忙 3 D3D 全屏 4 演示模式 6 安静时间
            // （与 Python 版一致：用系统自己的「适不适合弹通知」判断）
            match SHQueryUserNotificationState() {
                Ok(state) => matches!(state.0, 1 | 2 | 3 | 4 | 6),
                Err(_) => false,
            }
        }
    }
}

#[cfg(not(windows))]
mod imp {
    pub fn idle_seconds() -> f64 {
        0.0
    }
    pub fn user_busy() -> bool {
        false
    }
}

pub use imp::{idle_seconds, user_busy};

/// 不适合提醒的原因：'away' 离开 / 'busy' 开会全屏 / None
pub fn away_reason(idle_min: i64) -> Option<&'static str> {
    if idle_seconds() >= idle_min as f64 * 60.0 {
        return Some("away");
    }
    if user_busy() {
        return Some("busy");
    }
    None
}
