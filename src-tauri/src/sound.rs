//! 提示音：rodio 播放运行时合成的柔和双音"叮咚"
//! （原版是刺耳的系统 beep；合成音无需任何音频文件，体积零增加）

use rodio::{OutputStream, Sink, Source};
use std::time::Duration;

/// 简单的正弦包络音源
struct Chime {
    freq: f32,
    sample: u64,
    total: u64,
    sample_rate: u32,
}

impl Chime {
    fn new(freq: f32, secs: f32) -> Self {
        let sample_rate = 44100;
        Chime {
            freq,
            sample: 0,
            total: (secs * sample_rate as f32) as u64,
            sample_rate: sample_rate as u32,
        }
    }
}

impl Iterator for Chime {
    type Item = f32;
    fn next(&mut self) -> Option<f32> {
        if self.sample >= self.total {
            return None;
        }
        let t = self.sample as f32 / self.sample_rate as f32;
        // 指数衰减包络：柔和起落
        let env = (-3.5 * t / (self.total as f32 / self.sample_rate as f32)).exp();
        let v = (2.0 * std::f32::consts::PI * self.freq * t).sin() * env * 0.35;
        self.sample += 1;
        Some(v)
    }
}

impl Source for Chime {
    fn current_frame_len(&self) -> Option<usize> {
        None
    }
    fn channels(&self) -> u16 {
        1
    }
    fn sample_rate(&self) -> u32 {
        self.sample_rate
    }
    fn total_duration(&self) -> Option<Duration> {
        Some(Duration::from_secs_f32(
            self.total as f32 / self.sample_rate as f32,
        ))
    }
}

pub fn play_chime() {
    std::thread::spawn(|| {
        let result = (|| -> Result<(), Box<dyn std::error::Error>> {
            let (_stream, handle) = OutputStream::try_default()?;
            let sink = Sink::try_new(&handle)?;
            // 880Hz → 660Hz 的柔和双音
            sink.append(Chime::new(880.0, 0.35));
            sink.append(Chime::new(660.0, 0.5));
            sink.sleep_until_end();
            Ok(())
        })();
        if let Err(e) = result {
            crate::data::log_error(&format!("play_chime failed: {}", e));
        }
    });
}
