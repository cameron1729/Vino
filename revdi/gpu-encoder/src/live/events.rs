// SPDX-License-Identifier: GPL-2.0-or-later
//! The supervisor uses the first records for monitor selection and layout.
//! After readiness, diagnostics must never stop a working daily display.

use anyhow::{ensure, Result};
use serde_json::Value;
use std::fs::{File, OpenOptions};
use std::io::{BufWriter, Write};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::Path;

const MAX_BYTES: usize = 32 * 1024 * 1024;
const MAX_LINE: usize = 64 * 1024;
const MAX_RECORDS: usize = 65_536;
const FINAL_RESERVE: usize = 2 * MAX_LINE;

pub(super) fn open(dir: &Path, path: &Path, daily: bool) -> Result<Journal> {
    let file = if daily {
        ensure!(
            path == dir.join("events.jsonl"),
            "unexpected daily log path"
        );
        // The supervisor has created the single writable file in the
        // protected staging directory. Never create or truncate it at open.
        let file = OpenOptions::new()
            .append(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(path)?;
        let meta = file.metadata()?;
        ensure!(
            meta.is_file() && meta.nlink() == 1 && meta.len() == 0,
            "daily log must be an empty regular file without aliases"
        );
        file
    } else {
        File::create(path)?
    };
    Ok(Journal::new(BufWriter::new(file), daily))
}

pub(super) struct Journal {
    sink: Option<BufWriter<File>>,
    remaining: Option<usize>,
    records: usize,
    optional: bool,
    baseline: Option<(usize, usize)>,
    last_health: Option<f64>,
    gap: bool,
    ending: bool,
}

impl Journal {
    fn new(sink: BufWriter<File>, daily: bool) -> Self {
        Self {
            sink: Some(sink),
            remaining: daily.then_some(MAX_BYTES),
            records: 0,
            optional: false,
            baseline: None,
            last_health: None,
            gap: false,
            ending: false,
        }
    }

    pub(super) fn layout_verified(&mut self) {
        self.optional = self.remaining.is_some();
    }

    fn check(&mut self, result: std::io::Result<()>) -> Result<()> {
        if let Err(e) = result {
            if !self.optional {
                return Err(e.into());
            }
            self.sink = None;
            eprintln!("Daily log unavailable, continuing without diagnostics ({e})");
        }
        Ok(())
    }

    // Retain startup, both monitor identities and the first health sample.
    // The next sample has cumulative counters, so old samples can be dropped
    // without losing the worker CPU or capture baselines. Never reopen a path.
    fn trim(&mut self, keep: usize, bytes: usize) -> std::io::Result<()> {
        let sink = self.sink.as_mut().expect("active daily journal");
        sink.flush()?;
        let file = sink.get_ref();
        let meta = file.metadata()?;
        if !meta.is_file() || meta.nlink() != 1 || meta.len() != bytes as u64 || keep > bytes {
            return Err(std::io::Error::other("daily log changed before trimming"));
        }
        file.set_len(keep as u64)
    }

    pub(super) fn event(&mut self, mut value: Value) -> Result<()> {
        let Some(sink) = &mut self.sink else {
            return Ok(());
        };
        let Some(mut remaining) = self.remaining else {
            serde_json::to_writer(&mut *sink, &value)?;
            sink.write_all(b"\n")?;
            return Ok(());
        };
        self.ending |= matches!(
            value["event"].as_str(),
            Some("session_end" | "outputs_blanked" | "gpu_totals" | "exit")
        ) || value["phase"] == "stopping";
        let health = self.optional && value["event"] == "health";
        if health {
            if let Some(now) = value["elapsed_s"].as_f64() {
                self.gap |= self.last_health.is_some_and(|last| now - last > 30.0);
                self.last_health = Some(now);
            }
            if let Some((bytes, count)) = self.baseline {
                if !self.ending && (remaining < 1024 * 1024 || self.records >= 63_000) {
                    if let Err(error) = self.trim(bytes, MAX_BYTES - remaining) {
                        return self.check(Err(error));
                    }
                    remaining = MAX_BYTES - bytes;
                    self.remaining = Some(remaining);
                    self.records = count;
                    value["history_trimmed"] = Value::Bool(true);
                    value["health_gap"] = Value::Bool(self.gap);
                }
            }
        }
        let mut line = serde_json::to_vec(&value)?;
        line.push(b'\n');
        let (reserve, record_reserve) = if self.ending {
            (0, 0)
        } else {
            (FINAL_RESERVE, 16)
        };
        if line.len() > MAX_LINE
            || line.len() + reserve > remaining
            || self.records + record_reserve >= MAX_RECORDS
        {
            ensure!(self.optional, "daily log full before layout verification");
            return Ok(());
        }
        remaining -= line.len();
        self.remaining = Some(remaining);
        self.records += 1;
        if health && self.baseline.is_none() {
            self.baseline = Some((MAX_BYTES - remaining, self.records));
        }
        let result = self
            .sink
            .as_mut()
            .expect("active daily journal")
            .write_all(&line);
        self.check(result)
    }

    pub(super) fn flush(&mut self) -> Result<()> {
        if let Some(sink) = &mut self.sink {
            let result = sink.flush();
            self.check(result)?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    struct Scratch(std::path::PathBuf);
    impl Scratch {
        fn create() -> Result<Self> {
            let path = std::env::temp_dir().join(format!(
                "vino-events-{}-{}",
                std::process::id(),
                super::super::monotonic_ns()?
            ));
            std::fs::create_dir(&path)?;
            File::create_new(path.join("events.jsonl"))?;
            Ok(Self(path))
        }

        fn file(&self) -> std::path::PathBuf {
            self.0.join("events.jsonl")
        }
        fn journal(&self) -> Result<Journal> {
            open(&self.0, &self.file(), true)
        }
    }

    impl Drop for Scratch {
        fn drop(&mut self) {
            let _ = std::fs::remove_file(self.file());
            let _ = std::fs::remove_file(self.0.join("alias"));
            let _ = std::fs::remove_dir(&self.0);
        }
    }

    #[test]
    fn permanent_log_keeps_first_and_recent_counters_across_repeated_trims() -> Result<()> {
        let scratch = Scratch::create()?;
        let mut journal = scratch.journal()?;
        journal.event(json!({"event":"start", "duration_s":0}))?;
        journal.event(json!({"event":"dual_ready"}))?;
        journal.layout_verified();
        for t in [1, 11, 21, 31, 41, 51, 61, 71] {
            if t == 21 || t == 61 {
                // Force the record budget. Production also limits bytes.
                journal.records = 63_000;
            }
            journal.event(json!({"event":"health", "elapsed_s":t, "captures":t*59}))?;
        }
        journal.flush()?;
        let data = std::fs::read_to_string(scratch.file())?;
        let rows = data
            .lines()
            .map(serde_json::from_str::<Value>)
            .collect::<Result<Vec<_>, _>>()?;
        assert_eq!(rows.len(), 5);
        assert_eq!(rows[0]["event"], "start");
        assert_eq!(rows[1]["event"], "dual_ready");
        assert_eq!(rows[2]["captures"], 59);
        assert_eq!(rows[3]["elapsed_s"], 61);
        assert_eq!(rows[3]["history_trimmed"], true);
        assert_eq!(rows[3]["health_gap"], false);
        assert_eq!(rows[4]["captures"], 71 * 59);
        assert!(rows[4].get("history_trimmed").is_none());
        journal.records = 63_000;
        journal.event(json!({"event":"health","elapsed_s":110}))?;
        journal.records = 63_000;
        journal.event(json!({"event":"health","elapsed_s":120}))?;
        journal.event(json!({"event":"session_end"}))?;
        journal.records = 63_000;
        journal.event(json!({"event":"health","elapsed_s":121}))?;
        journal.event(json!({"event":"exit"}))?;
        journal.flush()?;
        let data = std::fs::read_to_string(scratch.file())?;
        let rows = data
            .lines()
            .map(serde_json::from_str::<Value>)
            .collect::<Result<Vec<_>, _>>()?;
        assert_eq!(rows[3]["health_gap"], true);
        assert_eq!(rows[3]["elapsed_s"], 120);
        assert_eq!(rows[4]["event"], "session_end");
        assert_eq!(rows[5]["event"], "health");
        assert_eq!(rows[6]["event"], "exit");
        Ok(())
    }

    #[test]
    fn changed_or_linked_daily_file_disables_logging_instead_of_truncating() -> Result<()> {
        for linked in [false, true] {
            let scratch = Scratch::create()?;
            let mut journal = scratch.journal()?;
            journal.layout_verified();
            journal.event(json!({"event":"health","elapsed_s":1}))?;
            journal.event(json!({"event":"health","elapsed_s":11}))?;
            journal.flush()?;
            if linked {
                std::fs::hard_link(scratch.file(), scratch.0.join("alias"))?;
            } else {
                OpenOptions::new()
                    .append(true)
                    .open(scratch.file())?
                    .write_all(b"x")?;
            }
            let before = std::fs::read(scratch.file())?;
            journal.records = 63_000;
            journal.event(json!({"event":"health","elapsed_s":21}))?;
            assert!(journal.sink.is_none());
            assert_eq!(std::fs::read(scratch.file())?, before);
        }
        Ok(())
    }

    #[test]
    fn daily_budget_keeps_final_records_without_truncating_lines() -> Result<()> {
        let scratch = Scratch::create()?;
        let mut journal = scratch.journal()?;
        journal.event(json!({"event":"dual_ready"}))?;
        journal.layout_verified();
        journal.remaining = Some(FINAL_RESERVE);
        journal.event(json!({"event":"health"}))?;
        journal.event(json!({"event":"phase","phase":"stopping"}))?;
        journal.event(json!({"event":"gpu_totals"}))?;
        journal.event(json!({"event":"exit"}))?;
        journal.flush()?;
        let log = std::fs::read_to_string(scratch.file())?;
        assert!(log.ends_with('\n'));
        let records = log
            .lines()
            .map(|l| serde_json::from_str::<Value>(l).unwrap()["event"].clone())
            .collect::<Vec<_>>();
        assert_eq!(records, ["dual_ready", "phase", "gpu_totals", "exit"]);
        Ok(())
    }

    #[test]
    fn storage_failure_is_nonfatal_only_after_daily_layout_verification() -> Result<()> {
        for (daily, ready) in [(false, true), (true, false), (true, true)] {
            let mut journal = Journal::new(
                BufWriter::new(File::options().write(true).open("/dev/full")?),
                daily,
            );
            if ready {
                journal.layout_verified();
            }
            journal.event(json!({"event":"test"}))?;
            assert_eq!(journal.flush().is_ok(), daily && ready);
            if ready && daily {
                assert!(journal.sink.is_none());
                journal.event(json!({"event":"exit"}))?;
                journal.flush()?;
            }
        }
        Ok(())
    }
}
