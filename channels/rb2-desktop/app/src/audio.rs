//! Recording from the default microphone (to a mono 16-bit WAV) and playing a reply's audio. Both
//! run on their own threads: a cpal stream is not `Send` on every platform, and playback blocks.

use std::io::Cursor;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

use cpal::traits::{DeviceTrait, HostTrait, StreamTrait};
use cpal::{FromSample, SampleFormat, SizedSample};

/// The longest recording kept; the server caps the upload too.
const MAX_RECORDING: Duration = Duration::from_secs(60);

/// A recording in progress. [`Recording::finish`] stops it and answers the WAV bytes.
pub struct Recording {
    stop: Sender<()>,
    done: Receiver<Result<Vec<u8>, String>>,
}

impl Recording {
    /// Start recording from the default input device; fails when there is none or it will not open.
    pub fn start() -> Result<Self, String> {
        let (stop_tx, stop_rx) = mpsc::channel::<()>();
        let (done_tx, done_rx) = mpsc::channel();
        let (ready_tx, ready_rx) = mpsc::channel::<Result<(), String>>();
        thread::spawn(move || {
            let opened = open_input();
            let (stream, rate, samples) = match opened {
                Ok(parts) => parts,
                Err(e) => {
                    let _ = ready_tx.send(Err(e));
                    return;
                }
            };
            if let Err(e) = stream.play() {
                let _ = ready_tx.send(Err(format!("the microphone would not start: {e}")));
                return;
            }
            let _ = ready_tx.send(Ok(()));
            let _ = stop_rx.recv_timeout(MAX_RECORDING);
            drop(stream);
            let samples = std::mem::take(&mut *samples.lock().expect("recording buffer"));
            let _ = done_tx.send(encode_wav(&samples, rate));
        });
        match ready_rx.recv_timeout(Duration::from_secs(3)) {
            Ok(Ok(())) => Ok(Self { stop: stop_tx, done: done_rx }),
            Ok(Err(e)) => Err(e),
            Err(_) => Err("the microphone did not open in time".to_string()),
        }
    }

    /// Stop and answer the WAV bytes. Blocks briefly while the stream closes.
    pub fn finish(self) -> Result<Vec<u8>, String> {
        let _ = self.stop.send(());
        self.done
            .recv_timeout(Duration::from_secs(5))
            .map_err(|_| "the recording did not finish".to_string())?
    }
}

type Opened = (cpal::Stream, u32, Arc<Mutex<Vec<i16>>>);

fn open_input() -> Result<Opened, String> {
    let host = cpal::default_host();
    let device = host.default_input_device().ok_or("no microphone found")?;
    let config = device
        .default_input_config()
        .map_err(|e| format!("the microphone has no usable format: {e}"))?;
    let rate = config.sample_rate().0;
    let channels = config.channels() as usize;
    let samples = Arc::new(Mutex::new(Vec::<i16>::new()));
    let stream_config: cpal::StreamConfig = config.clone().into();
    let stream = match config.sample_format() {
        SampleFormat::F32 => build::<f32>(&device, &stream_config, channels, samples.clone()),
        SampleFormat::I16 => build::<i16>(&device, &stream_config, channels, samples.clone()),
        SampleFormat::U16 => build::<u16>(&device, &stream_config, channels, samples.clone()),
        SampleFormat::I32 => build::<i32>(&device, &stream_config, channels, samples.clone()),
        other => Err(format!("the microphone's sample format {other:?} is not supported")),
    }?;
    Ok((stream, rate, samples))
}

fn build<T>(
    device: &cpal::Device,
    config: &cpal::StreamConfig,
    channels: usize,
    sink: Arc<Mutex<Vec<i16>>>,
) -> Result<cpal::Stream, String>
where
    T: SizedSample,
    i16: FromSample<T>,
{
    device
        .build_input_stream(
            config,
            move |data: &[T], _: &cpal::InputCallbackInfo| {
                if let Ok(mut buffer) = sink.lock() {
                    // Mono: the first channel of each frame.
                    buffer.extend(
                        data.chunks(channels.max(1)).map(|frame| frame[0].to_sample::<i16>()),
                    );
                }
            },
            |error| eprintln!("ragbits-desktop: microphone error: {error}"),
            None,
        )
        .map_err(|e| format!("the microphone would not open: {e}"))
}

fn encode_wav(samples: &[i16], rate: u32) -> Result<Vec<u8>, String> {
    if samples.is_empty() {
        return Err("nothing was recorded".to_string());
    }
    let spec = hound::WavSpec {
        channels: 1,
        sample_rate: rate,
        bits_per_sample: 16,
        sample_format: hound::SampleFormat::Int,
    };
    let mut cursor = Cursor::new(Vec::new());
    {
        let mut writer = hound::WavWriter::new(&mut cursor, spec).map_err(|e| e.to_string())?;
        for sample in samples {
            writer.write_sample(*sample).map_err(|e| e.to_string())?;
        }
        writer.finalize().map_err(|e| e.to_string())?;
    }
    Ok(cursor.into_inner())
}

/// Play `bytes` (MP3 or WAV) on the default output until it ends or `stop` is set.
pub fn play(bytes: Vec<u8>, stop: Arc<AtomicBool>) -> Result<(), String> {
    let (_stream, handle) =
        rodio::OutputStream::try_default().map_err(|e| format!("no speaker: {e}"))?;
    let sink =
        rodio::Sink::try_new(&handle).map_err(|e| format!("the speaker would not open: {e}"))?;
    let source = rodio::Decoder::new(Cursor::new(bytes))
        .map_err(|e| format!("the reply's audio would not play: {e}"))?;
    sink.append(source);
    while !sink.empty() {
        if stop.load(Ordering::Relaxed) {
            sink.stop();
            break;
        }
        thread::sleep(Duration::from_millis(50));
    }
    Ok(())
}

fn voxtype_transcript(output: &str) -> String {
    let lines: Vec<_> = output.trim().lines().collect();
    let start = if lines.len() >= 3
        && lines[0].starts_with("Loading audio file: \"")
        && lines[1].starts_with("Audio format: ")
        && lines[2].starts_with("Processing ")
    {
        3
    } else {
        0
    };
    lines[start..].join("\n").trim().to_string()
}

/// VoxType consumes mono 16 kHz WAV, without touching its dictation daemon or keyboard output.
pub fn voxtype(wav: Vec<u8>, cancelled: &AtomicBool) -> Result<String, String> {
    let mut reader = hound::WavReader::new(Cursor::new(wav)).map_err(|e| e.to_string())?;
    let rate = reader.spec().sample_rate;
    let samples =
        reader.samples::<i16>().collect::<Result<Vec<_>, _>>().map_err(|e| e.to_string())?;
    let count = samples.len() as u64 * 16_000 / rate as u64;
    let resampled: Vec<i16> = (0..count)
        .map(|i| {
            let position = i as f64 * rate as f64 / 16_000.0;
            let left = position as usize;
            let fraction = position.fract();
            let a = samples[left] as f64;
            let b = samples.get(left + 1).copied().unwrap_or(samples[left]) as f64;
            (a + (b - a) * fraction) as i16
        })
        .collect();
    let path = std::env::temp_dir().join(format!("ragbits-voice-{}.wav", uuid::Uuid::new_v4()));
    let result = (|| {
        use std::io::Write;
        let mut options = std::fs::OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        options
            .open(&path)
            .and_then(|mut f| {
                f.write_all(&encode_wav(&resampled, 16_000).map_err(std::io::Error::other)?)
            })
            .map_err(|e| e.to_string())?;
        let output = crate::process::run(
            std::process::Command::new("voxtype")
                .args(["--quiet", "--flash-attention", "transcribe"])
                .arg(&path),
            cancelled,
            Duration::from_secs(90),
        )?;
        if output.code != Some(0) {
            return Err("VoxType transcription failed; check its local model configuration".into());
        }
        String::from_utf8(output.stdout).map(|s| voxtype_transcript(&s)).map_err(|e| e.to_string())
    })();
    let _ = std::fs::remove_file(path);
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn voxtype_diagnostics_are_not_sent_as_speech() {
        assert_eq!(voxtype_transcript("Loading audio file: \"test.wav\"\nAudio format: 16000 Hz\nProcessing 16000 samples...\n\nhello"), "hello");
        assert_eq!(
            voxtype_transcript("Processing the invoices is my job"),
            "Processing the invoices is my job"
        );
    }

    #[test]
    fn a_recording_is_a_mono_16_bit_wav() {
        let wav = encode_wav(&[0, 1000, -1000, 0], 16_000).unwrap();
        let reader = hound::WavReader::new(Cursor::new(wav)).unwrap();
        assert_eq!(reader.spec().channels, 1);
        assert_eq!(reader.spec().sample_rate, 16_000);
        assert_eq!(reader.len(), 4);
        assert!(encode_wav(&[], 16_000).is_err());
    }
}
